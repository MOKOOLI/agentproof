"""PostgreSQL tenant-scoped human approval records for browser runs."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any, Literal, cast

from agentproof.browser_approvals import BrowserApproval
from agentproof.browser_runs import BrowserRunStatus
from agentproof.postgres_browser_runs import PostgresBrowserRunStore


class PostgresBrowserApprovalStore:
    """Persist approval evidence in the same PostgreSQL control-plane database."""

    def __init__(
        self,
        run_store: PostgresBrowserRunStore,
        *,
        table_name: str = "agentproof_browser_approvals",
    ) -> None:
        if not isinstance(run_store, PostgresBrowserRunStore):
            raise TypeError("run_store must be a PostgresBrowserRunStore")
        if not isinstance(table_name, str) or not re.fullmatch(
            r"agentproof_[a-z0-9_]{1,40}", table_name
        ):
            raise ValueError("table_name must be a safe agentproof_ SQL identifier")
        self.run_store = run_store
        self.table_name = table_name

    @staticmethod
    def _digest(
        tenant_id: str, run_id: str, requested_by: str, step_index: int,
        action: str, resource: str, plan_digest: str,
        manifest_digest: str, policy_revision: str,
    ) -> str:
        value = json.dumps(
            {"tenant_id": tenant_id, "run_id": run_id,
             "requested_by": requested_by, "step_index": step_index,
             "action": action, "resource": resource, "plan_digest": plan_digest,
             "manifest_digest": manifest_digest, "policy_revision": policy_revision},
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _from_row(row: tuple[object, ...]) -> BrowserApproval:
        if len(row) != 16:
            raise ValueError("stored browser approval row has an invalid shape")
        if isinstance(row[4], bool) or not isinstance(row[4], int):
            raise ValueError("stored browser approval step index is invalid")
        text_fields = (0, 1, 2, 3, 5, 6, 7)
        if any(not isinstance(row[index], str) for index in text_fields):
            raise ValueError("stored browser approval row contains invalid text fields")
        if row[8] not in ("pending", "approved", "denied"):
            raise ValueError("stored browser approval status is invalid")
        if not isinstance(row[9], datetime):
            raise ValueError("stored browser approval timestamp is invalid")
        if row[10] is not None and not isinstance(row[10], datetime):
            raise ValueError("stored browser approval decision timestamp is invalid")
        if row[11] is not None and not isinstance(row[11], str):
            raise ValueError("stored browser approval decision identity is invalid")
        if row[12] is not None and not isinstance(row[12], str):
            raise ValueError("stored browser approval reason is invalid")
        for value in row[13:16]:
            if value is not None and (
                not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value.strip())
            ):
                raise ValueError("stored browser approval binding digest is malformed")
        return BrowserApproval(
            approval_id=cast(str, row[0]),
            tenant_id=cast(str, row[1]),
            run_id=cast(str, row[2]),
            requested_by=cast(str, row[3]),
            step_index=row[4],
            action=cast(str, row[5]),
            resource=cast(str, row[6]),
            request_digest=cast(str, row[7]).strip(),
            status=row[8],
            created_at=row[9].isoformat(),
            decided_at=row[10].isoformat() if isinstance(row[10], datetime) else None,
            decided_by=row[11],
            reason=row[12],
            plan_digest=cast(str | None, row[13]),
            manifest_digest=cast(str | None, row[14]),
            policy_revision=cast(str | None, row[15]),
        )

    @staticmethod
    def _select_sql(table_name: str) -> str:
        return f"""
            SELECT approval_id, tenant_id, run_id, requested_by, step_index,
                   action, resource, request_digest, status, created_at,
                   decided_at, decided_by, reason, plan_digest,
                   manifest_digest, policy_revision
            FROM {table_name}
        """

    def request(
        self,
        tenant_id: str,
        run_id: str,
        requested_by: str,
        *,
        step_index: int,
        action: str,
        resource: str,
    ) -> BrowserApproval:
        for name, value in (
            ("tenant_id", tenant_id), ("run_id", run_id),
            ("requested_by", requested_by), ("action", action), ("resource", resource),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if isinstance(step_index, bool) or not isinstance(step_index, int) or step_index < 0:
            raise ValueError("step_index must be a non-negative integer")
        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT created_by, status, cancel_requested "
                    f"FROM {self.run_store.runs_table} "
                    "WHERE tenant_id = %s AND run_id = %s FOR UPDATE",
                    (tenant_id, run_id),
                )
                run = cursor.fetchone()
                if run is None:
                    raise KeyError("browser run not found")
                if run[0] != requested_by:
                    raise PermissionError("only the run creator may request browser approval")
                if (
                    BrowserRunStatus(run[1]) is not BrowserRunStatus.AWAITING_APPROVAL
                    or bool(run[2])
                ):
                    raise ValueError("browser run must be awaiting approval and not cancelled")
                cursor.execute(
                    f"SELECT payload FROM {self.run_store.events_table} "
                    "WHERE tenant_id = %s AND run_id = %s "
                    "AND event_type = 'worker.approval_required' "
                    "ORDER BY sequence DESC LIMIT 1",
                    (tenant_id, run_id),
                )
                checkpoint_row = cursor.fetchone()
                if checkpoint_row is None:
                    raise ValueError("durable browser approval checkpoint is missing")
                checkpoint_payload: Any = checkpoint_row[0]
                if isinstance(checkpoint_payload, str):
                    checkpoint_payload = json.loads(checkpoint_payload)
                if not isinstance(checkpoint_payload, dict):
                    raise ValueError("durable browser approval checkpoint is malformed")
                if (
                    checkpoint_payload.get("index") != step_index
                    or checkpoint_payload.get("action") != action
                    or checkpoint_payload.get("resource") != resource
                ):
                    raise ValueError("approval request does not match the durable browser checkpoint")
                bindings = {
                    "plan_digest": checkpoint_payload.get("plan_digest"),
                    "manifest_digest": checkpoint_payload.get("manifest_digest"),
                    "policy_revision": checkpoint_payload.get("policy_revision"),
                }
                for field_name, binding_value in bindings.items():
                    if not isinstance(binding_value, str) or not re.fullmatch(r"[0-9a-f]{64}", binding_value):
                        raise ValueError(f"checkpoint {field_name} is missing or malformed")
                plan_digest = bindings["plan_digest"]
                manifest_digest = bindings["manifest_digest"]
                policy_revision = bindings["policy_revision"]
                assert isinstance(plan_digest, str)
                assert isinstance(manifest_digest, str)
                assert isinstance(policy_revision, str)
                digest = self._digest(
                    tenant_id, run_id, requested_by, step_index, action, resource,
                    plan_digest, manifest_digest, policy_revision,
                )
                cursor.execute(
                    self._select_sql(self.table_name)
                    + " WHERE tenant_id = %s AND run_id = %s AND request_digest = %s "
                    "ORDER BY created_at DESC LIMIT 1",
                    (tenant_id, run_id, digest),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    return self._from_row(existing)
                approval_id = uuid.uuid4().hex
                now = datetime.now(UTC)
                cursor.execute(
                    f"""
                    INSERT INTO {self.table_name} (
                        tenant_id, approval_id, run_id, requested_by, step_index,
                        action, resource, request_digest, status, created_at,
                        plan_digest, manifest_digest, policy_revision
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s)
                    """,
                    (
                        tenant_id, approval_id, run_id, requested_by, step_index,
                        action, resource, digest, now, bindings["plan_digest"],
                        bindings["manifest_digest"], bindings["policy_revision"],
                    ),
                )
                self.run_store._append_event(
                    cursor, tenant_id, run_id, "approval.requested",
                    {
                        "approval_id": approval_id,
                        "step_index": step_index,
                        "action": action,
                        "request_digest": digest,
                    },
                )
        result = self.get(tenant_id, approval_id)
        if result is None:
            raise RuntimeError("created approval could not be retrieved")
        return result

    def pause_and_request(
        self,
        tenant_id: str,
        run_id: str,
        requested_by: str,
        *,
        step_index: int,
        action: str,
        resource: str,
        plan_digest: str,
        manifest_digest: str,
        policy_revision: str,
        resume_store: Any | None = None,
        attempt_id: str | None = None,
        job_id: str | None = None,
        worker_id: str | None = None,
        lease_token: str | None = None,
    ) -> BrowserApproval:
        """Atomically checkpoint a running resume and create its fresh approval.

        The run pause, immutable checkpoint event, and pending approval record
        commit together so a worker crash cannot leave an approval pause with
        no corresponding human-review request. When a resume lease is supplied,
        the exact queue lease and claimed attempt are also fenced and marked
        paused in this same transaction. The queue job remains leased so the
        worker can acknowledge it; a retry after a crash observes the paused
        attempt and becomes a no-op.
        """
        for name, value in (
            ("tenant_id", tenant_id), ("run_id", run_id),
            ("requested_by", requested_by), ("action", action),
            ("resource", resource), ("plan_digest", plan_digest),
            ("manifest_digest", manifest_digest), ("policy_revision", policy_revision),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if isinstance(step_index, bool) or not isinstance(step_index, int) or step_index < 0:
            raise ValueError("step_index must be a non-negative integer")
        for name, value in (
            ("plan_digest", plan_digest), ("manifest_digest", manifest_digest),
            ("policy_revision", policy_revision),
        ):
            if not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError(f"{name} must be a lowercase SHA-256 digest")

        lease_values = (resume_store, attempt_id, job_id, worker_id, lease_token)
        has_lease = any(value is not None for value in lease_values)
        if has_lease and any(value is None for value in lease_values):
            raise ValueError("resume_store and complete lease identity must be supplied together")
        if resume_store is not None:
            if getattr(resume_store, "run_store", None) is not self.run_store:
                raise ValueError("resume_store must share the approval store PostgreSQL run_store")
            for lease_field, lease_value in (
                ("attempt_id", attempt_id), ("job_id", job_id),
                ("worker_id", worker_id), ("lease_token", lease_token),
            ):
                if not isinstance(lease_value, str) or not lease_value.strip():
                    raise ValueError(f"{lease_field} must be a non-empty string")

        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                if resume_store is not None:
                    cursor.execute(
                        f"""
                        SELECT run_id, job_kind, attempt_id, lease_owner,
                               lease_token, lease_expires_at
                        FROM {resume_store.jobs_table}
                        WHERE tenant_id = %s AND job_id = %s
                          AND status = 'leased' AND lease_expires_at > NOW()
                        FOR UPDATE
                        """,
                        (tenant_id, job_id),
                    )
                    job = cursor.fetchone()
                    if job is None or (
                        job[0] != run_id or job[1] != "resume"
                        or job[2] != attempt_id or job[3] != worker_id
                        or job[4] != lease_token or job[5] is None
                    ):
                        raise PermissionError("resume queue lease identity does not match approval pause")
                    cursor.execute("SELECT %s > NOW()", (job[5],))
                    if not bool(cursor.fetchone()[0]):
                        raise PermissionError("resume queue lease expired before approval pause")

                    cursor.execute(
                        f"""
                        SELECT run_id, status, lease_owner, lease_token, lease_expires_at
                        FROM {resume_store.attempts_table}
                        WHERE tenant_id = %s AND attempt_id = %s
                        FOR UPDATE
                        """,
                        (tenant_id, attempt_id),
                    )
                    attempt = cursor.fetchone()
                    if attempt is None or (
                        attempt[0] != run_id or attempt[1] != "claimed"
                        or attempt[2] != worker_id or attempt[3] != lease_token
                        or attempt[4] is None
                    ):
                        raise PermissionError("resume attempt is not owned by the active worker lease")
                    cursor.execute("SELECT %s > NOW()", (attempt[4],))
                    if not bool(cursor.fetchone()[0]):
                        raise PermissionError("resume attempt lease expired before approval pause")

                cursor.execute(
                    f"SELECT created_by, status, cancel_requested "
                    f"FROM {self.run_store.runs_table} "
                    "WHERE tenant_id = %s AND run_id = %s FOR UPDATE",
                    (tenant_id, run_id),
                )
                run = cursor.fetchone()
                if run is None:
                    raise KeyError("browser run not found")
                if run[0] != requested_by:
                    raise PermissionError("only the run creator may request browser approval")
                if BrowserRunStatus(run[1]) is not BrowserRunStatus.RUNNING or bool(run[2]):
                    raise ValueError("only an active running browser run can pause for approval")

                digest = self._digest(
                    tenant_id, run_id, requested_by, step_index, action, resource,
                    plan_digest, manifest_digest, policy_revision,
                )
                now = datetime.now(UTC)
                checkpoint = {
                    "index": step_index,
                    "action": action,
                    "resource": resource,
                    "plan_digest": plan_digest,
                    "manifest_digest": manifest_digest,
                    "policy_revision": policy_revision,
                }
                cursor.execute(
                    f"UPDATE {self.run_store.runs_table} "
                    "SET status = %s, updated_at = %s "
                    "WHERE tenant_id = %s AND run_id = %s AND status = %s",
                    (
                        BrowserRunStatus.AWAITING_APPROVAL.value, now,
                        tenant_id, run_id, BrowserRunStatus.RUNNING.value,
                    ),
                )
                if int(cursor.rowcount) != 1:
                    raise RuntimeError("browser run changed while pausing for approval")
                self.run_store._append_event(
                    cursor, tenant_id, run_id, "run.status_changed",
                    {"from": BrowserRunStatus.RUNNING.value,
                     "to": BrowserRunStatus.AWAITING_APPROVAL.value, "error": None},
                )
                self.run_store._append_event(
                    cursor, tenant_id, run_id, "worker.approval_required", checkpoint
                )
                cursor.execute(
                    self._select_sql(self.table_name)
                    + " WHERE tenant_id = %s AND run_id = %s AND request_digest = %s "
                    "ORDER BY created_at DESC LIMIT 1",
                    (tenant_id, run_id, digest),
                )
                existing = cursor.fetchone()
                if existing is not None and existing[8] == "pending":
                    approval_id = cast(str, existing[0])
                else:
                    # A prior approved/denied record is immutable evidence and
                    # must never be recycled as the fresh human decision.
                    approval_id = uuid.uuid4().hex
                    cursor.execute(
                        f"""
                        INSERT INTO {self.table_name} (
                            tenant_id, approval_id, run_id, requested_by, step_index,
                            action, resource, request_digest, status, created_at,
                            plan_digest, manifest_digest, policy_revision
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s)
                        """,
                        (
                            tenant_id, approval_id, run_id, requested_by, step_index,
                            action, resource, digest, now, plan_digest,
                            manifest_digest, policy_revision,
                        ),
                    )
                    self.run_store._append_event(
                        cursor, tenant_id, run_id, "approval.requested",
                        {
                            "approval_id": approval_id,
                            "step_index": step_index,
                            "action": action,
                            "request_digest": digest,
                        },
                    )
                if resume_store is not None:
                    cursor.execute(
                        f"""
                        UPDATE {resume_store.attempts_table}
                        SET status = 'paused', lease_owner = NULL, lease_token = NULL,
                            lease_expires_at = NULL, updated_at = %s
                        WHERE tenant_id = %s AND attempt_id = %s AND status = 'claimed'
                          AND lease_owner = %s AND lease_token = %s
                        """,
                        (now, tenant_id, attempt_id, worker_id, lease_token),
                    )
                    if int(cursor.rowcount) != 1:
                        raise RuntimeError("resume attempt changed while pausing for approval")
                    self.run_store._append_event(
                        cursor, tenant_id, run_id, "approval.resume_attempt_finished",
                        {
                            "attempt_id": attempt_id,
                            "outcome": "paused",
                            "error_code": None,
                            "worker_id": worker_id,
                        },
                    )
        result = self.get(tenant_id, approval_id)
        if result is None:
            raise RuntimeError("created approval could not be retrieved")
        return result

    def get(self, tenant_id: str, approval_id: str) -> BrowserApproval | None:
        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    self._select_sql(self.table_name)
                    + " WHERE tenant_id = %s AND approval_id = %s",
                    (tenant_id, approval_id),
                )
                row = cursor.fetchone()
        return self._from_row(row) if row else None

    def list_for_run(self, tenant_id: str, run_id: str) -> tuple[BrowserApproval, ...]:
        if self.run_store.get_run(tenant_id, run_id) is None:
            return ()
        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    self._select_sql(self.table_name)
                    + " WHERE tenant_id = %s AND run_id = %s "
                    "ORDER BY created_at, approval_id",
                    (tenant_id, run_id),
                )
                rows = cursor.fetchall()
        return tuple(self._from_row(row) for row in rows)

    def decide(
        self,
        tenant_id: str,
        approval_id: str,
        decided_by: str,
        *,
        decision: Literal["approved", "denied"],
        expected_request_digest: str,
        reason: str | None = None,
    ) -> BrowserApproval:
        if not isinstance(decided_by, str) or not decided_by.strip():
            raise ValueError("decided_by must be a non-empty string")
        if decision not in ("approved", "denied"):
            raise ValueError("decision must be approved or denied")
        if not isinstance(expected_request_digest, str) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_request_digest
        ):
            raise ValueError("expected_request_digest must be a SHA-256 hex digest")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 1000):
            raise ValueError("reason must be a string of at most 1000 characters")

        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    self._select_sql(self.table_name)
                    + " WHERE tenant_id = %s AND approval_id = %s FOR UPDATE",
                    (tenant_id, approval_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise KeyError("browser approval not found")
                approval = self._from_row(row)
                if approval.status != "pending":
                    raise ValueError("approval has already been decided")
                if approval.request_digest != expected_request_digest:
                    raise ValueError("approval request digest does not match")
                cursor.execute(
                    f"SELECT status, cancel_requested FROM {self.run_store.runs_table} "
                    "WHERE tenant_id = %s AND run_id = %s FOR UPDATE",
                    (tenant_id, approval.run_id),
                )
                run = cursor.fetchone()
                if (
                    run is None
                    or BrowserRunStatus(run[0]) is not BrowserRunStatus.AWAITING_APPROVAL
                    or bool(run[1])
                ):
                    raise ValueError("browser run is no longer awaiting approval")
                if approval.requested_by == decided_by:
                    raise PermissionError("requester cannot approve their own browser action")
                now = datetime.now(UTC)
                cursor.execute(
                    f"""
                    UPDATE {self.table_name}
                    SET status = %s, decided_at = %s, decided_by = %s, reason = %s
                    WHERE tenant_id = %s AND approval_id = %s AND status = 'pending'
                    """,
                    (decision, now, decided_by, reason, tenant_id, approval_id),
                )
                if int(cursor.rowcount) != 1:
                    raise RuntimeError("approval decision was concurrently modified")
                self.run_store._append_event(
                    cursor, tenant_id, approval.run_id, "approval.decided",
                    {
                        "approval_id": approval_id,
                        "decision": decision,
                        "decided_by": decided_by,
                        "request_digest": approval.request_digest,
                    },
                )
        result = self.get(tenant_id, approval_id)
        if result is None:
            raise RuntimeError("decided approval could not be retrieved")
        return result
