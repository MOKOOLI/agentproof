"""Atomic one-time consumption of approved browser checkpoints.

This store creates durable resume attempts and transactional outbox entries,
binds attempts to fenced worker leases, persists trusted resume cursors, and
consumes one-time execution grants. It also finalizes attempt/run lifecycle
state atomically. Browser execution itself remains delegated to a dedicated
executor that revalidates every trusted boundary.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class ConsumedBrowserExecutionGrant:
    """Immutable at-most-once authorization claim bound to one worker lease."""

    tenant_id: str
    attempt_id: str
    run_id: str
    step_index: int
    action: str
    resource: str
    approval_digest: str
    checkpoint_digest: str
    lease_owner: str
    lease_token: str
    consumed_at: datetime


@dataclass(frozen=True, slots=True)
class BrowserResumeAttempt:
    tenant_id: str
    attempt_id: str
    approval_id: str
    run_id: str
    request_digest: str
    step_index: int
    action: str
    resource: str
    plan_digest: str
    manifest_digest: str
    policy_revision: str
    status: str
    resumed_by: str
    created_at: datetime
    updated_at: datetime
    lease_owner: str | None = None
    lease_token: str | None = None
    lease_expires_at: datetime | None = None


class PostgresBrowserApprovalResumeStore:
    """Consume one approved checkpoint exactly once within a tenant transaction."""

    def __init__(
        self,
        run_store: Any,
        *,
        attempts_table: str = "agentproof_browser_resume_attempts",
        outbox_table: str = "agentproof_browser_resume_outbox",
        approvals_table: str = "agentproof_browser_approvals",
        jobs_table: str = "agentproof_browser_jobs",
        plan_store: Any | None = None,
    ) -> None:
        for name, value in (
            ("attempts_table", attempts_table),
            ("outbox_table", outbox_table),
            ("approvals_table", approvals_table),
            ("jobs_table", jobs_table),
        ):
            if not isinstance(value, str) or not re.fullmatch(
                r"agentproof_[a-z0-9_]{1,40}", value
            ):
                raise ValueError(f"{name} must be a safe agentproof_ SQL identifier")
        if not callable(getattr(run_store, "_tenant_connection", None)) or not callable(
            getattr(run_store, "_append_event", None)
        ):
            raise ValueError("run_store must be a compatible PostgreSQL browser run store")
        self.run_store = run_store
        self.attempts_table = attempts_table
        self.outbox_table = outbox_table
        self.approvals_table = approvals_table
        if plan_store is not None and not callable(getattr(plan_store, "load_plan", None)):
            raise ValueError("plan_store must provide load_plan when configured")
        self.jobs_table = jobs_table
        self.plan_store = plan_store

    @staticmethod
    def _identity(name: str, value: str) -> None:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")

    @staticmethod
    def _digest(
        tenant_id: str,
        run_id: str,
        requested_by: str,
        step_index: int,
        action: str,
        resource: str,
        plan_digest: str,
        manifest_digest: str,
        policy_revision: str,
    ) -> str:
        value = json.dumps(
            {
                "tenant_id": tenant_id,
                "run_id": run_id,
                "requested_by": requested_by,
                "step_index": step_index,
                "action": action,
                "resource": resource,
                "plan_digest": plan_digest,
                "manifest_digest": manifest_digest,
                "policy_revision": policy_revision,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _from_row(row: tuple[Any, ...]) -> BrowserResumeAttempt:
        if len(row) not in {15, 18}:
            raise ValueError("stored browser resume attempt has an invalid shape")
        if isinstance(row[5], bool) or not isinstance(row[5], int) or row[5] < 0:
            raise ValueError("stored browser resume step index is invalid")
        for index in (0, 1, 2, 3, 4, 6, 7, 8, 9, 10, 11, 12):
            if not isinstance(row[index], str):
                raise ValueError("stored browser resume attempt contains invalid text fields")
        for index in (4, 8, 9, 10):
            if not re.fullmatch(r"[0-9a-f]{64}", row[index].strip()):
                raise ValueError("stored browser resume attempt contains an invalid digest")
        return BrowserResumeAttempt(*row)

    def consume_approved(
        self,
        tenant_id: str,
        approval_id: str,
        resumed_by: str,
        *,
        expected_request_digest: str,
    ) -> BrowserResumeAttempt:
        """Atomically consume approval, rebind checkpoint, queue run, and write outbox.

        The caller must enforce tenant-admin authorization before invoking this
        method. This transaction is evidence and scheduling intent only; no
        queue dispatcher or browser executor is enabled by this store.
        """
        self._identity("tenant_id", tenant_id)
        self._identity("approval_id", approval_id)
        self._identity("resumed_by", resumed_by)
        if not isinstance(expected_request_digest, str) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_request_digest
        ):
            raise ValueError("expected_request_digest must be a SHA-256 digest")

        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT approval_id, run_id, requested_by, step_index, action,
                           resource, request_digest, status, decided_by,
                           plan_digest, manifest_digest, policy_revision
                    FROM {self.approvals_table}
                    WHERE tenant_id = %s AND approval_id = %s
                    FOR UPDATE
                    """,
                    (tenant_id, approval_id),
                )
                approval = cursor.fetchone()
                if approval is None:
                    raise KeyError("browser approval not found")
                (
                    stored_approval_id, run_id, requested_by, step_index, action,
                    resource, request_digest, decision, decided_by,
                    plan_digest, manifest_digest, policy_revision,
                ) = approval
                if request_digest != expected_request_digest:
                    raise ValueError("approval request digest does not match")
                if decision != "approved" or not decided_by:
                    raise ValueError("only an approved browser action can be resumed")
                if requested_by == decided_by or requested_by == resumed_by:
                    raise PermissionError("requester cannot resume their own browser action")

                cursor.execute(
                    f"""
                    SELECT tenant_id, attempt_id, approval_id, run_id, request_digest,
                           step_index, action, resource, plan_digest, manifest_digest,
                           policy_revision, status, resumed_by, created_at, updated_at
                    FROM {self.attempts_table}
                    WHERE tenant_id = %s AND approval_id = %s
                    """,
                    (tenant_id, approval_id),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    attempt = self._from_row(existing)
                    if attempt.request_digest != expected_request_digest:
                        raise ValueError("existing resume attempt has a different request digest")
                    return attempt

                cursor.execute(
                    f"""
                    SELECT status, cancel_requested
                    FROM {self.run_store.runs_table}
                    WHERE tenant_id = %s AND run_id = %s
                    FOR UPDATE
                    """,
                    (tenant_id, run_id),
                )
                run = cursor.fetchone()
                if run is None:
                    raise KeyError("browser run not found")
                if run[0] != "awaiting_approval" or bool(run[1]):
                    raise ValueError("browser run is no longer eligible for resume")

                cursor.execute(
                    f"""
                    SELECT payload FROM {self.run_store.events_table}
                    WHERE tenant_id = %s AND run_id = %s
                      AND event_type = 'worker.approval_required'
                    ORDER BY sequence DESC LIMIT 1
                    """,
                    (tenant_id, run_id),
                )
                checkpoint_row = cursor.fetchone()
                if checkpoint_row is None:
                    raise ValueError("durable browser approval checkpoint is missing")
                checkpoint = checkpoint_row[0]
                if isinstance(checkpoint, str):
                    checkpoint = json.loads(checkpoint)
                if not isinstance(checkpoint, dict):
                    raise ValueError("durable browser approval checkpoint is malformed")
                expected_checkpoint = {
                    "index": step_index,
                    "action": action,
                    "resource": resource,
                    "plan_digest": plan_digest,
                    "manifest_digest": manifest_digest,
                    "policy_revision": policy_revision,
                }
                if any(checkpoint.get(key) != value for key, value in expected_checkpoint.items()):
                    raise ValueError("approval no longer matches the durable browser checkpoint")
                recomputed = self._digest(
                    tenant_id, run_id, requested_by, step_index, action, resource,
                    plan_digest, manifest_digest, policy_revision,
                )
                if recomputed != request_digest:
                    raise ValueError("stored approval digest is invalid")

                now = datetime.now(UTC)
                attempt_id = uuid.uuid4().hex
                cursor.execute(
                    f"""
                    INSERT INTO {self.attempts_table} (
                        tenant_id, attempt_id, approval_id, run_id, request_digest,
                        step_index, action, resource, plan_digest, manifest_digest,
                        policy_revision, status, resumed_by, created_at, updated_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        'queued', %s, %s, %s
                    )
                    """,
                    (
                        tenant_id, attempt_id, stored_approval_id, run_id,
                        request_digest, step_index, action, resource, plan_digest,
                        manifest_digest, policy_revision, resumed_by, now, now,
                    ),
                )
                cursor.execute(
                    f"""
                    UPDATE {self.run_store.runs_table}
                    SET status = 'queued', updated_at = %s
                    WHERE tenant_id = %s AND run_id = %s
                      AND status = 'awaiting_approval' AND cancel_requested = FALSE
                    """,
                    (now, tenant_id, run_id),
                )
                if int(cursor.rowcount) != 1:
                    raise RuntimeError("browser run changed during approval consumption")
                outbox_id = uuid.uuid4().hex
                cursor.execute(
                    f"""
                    INSERT INTO {self.outbox_table} (
                        tenant_id, outbox_id, attempt_id, run_id, status,
                        attempts, available_at, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, 'pending', 0, %s, %s, %s)
                    """,
                    (tenant_id, outbox_id, attempt_id, run_id, now, now, now),
                )
                self.run_store._append_event(
                    cursor, tenant_id, run_id, "approval.resume_queued",
                    {
                        "approval_id": approval_id,
                        "attempt_id": attempt_id,
                        "request_digest": request_digest,
                        "resumed_by": resumed_by,
                    },
                )
                self.run_store._append_event(
                    cursor, tenant_id, run_id, "run.status_changed",
                    {"from": "awaiting_approval", "to": "queued", "error": None},
                )

        result = self.get(tenant_id, attempt_id)
        if result is None:
            raise RuntimeError("created browser resume attempt could not be retrieved")
        return result


    def claim_for_lease(
        self,
        tenant_id: str,
        attempt_id: str,
        job_id: str,
        worker_id: str,
        lease_token: str,
    ) -> BrowserResumeAttempt:
        """Bind an attempt to a currently active, fenced resume-job lease.

        Rebinding is allowed only after the previous attempt lease has expired,
        which lets the queue retry after a worker crash without accepting a
        stale worker. This method does not authorize or execute browser actions.
        """
        for name, value in (
            ("tenant_id", tenant_id), ("attempt_id", attempt_id),
            ("job_id", job_id), ("worker_id", worker_id),
            ("lease_token", lease_token),
        ):
            self._identity(name, value)

        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT run_id, job_kind, attempt_id, lease_owner,
                           lease_token, lease_expires_at
                    FROM {self.jobs_table}
                    WHERE tenant_id = %s AND job_id = %s
                      AND status = 'leased' AND lease_expires_at > NOW()
                    FOR UPDATE
                    """,
                    (tenant_id, job_id),
                )
                job = cursor.fetchone()
                if job is None:
                    raise PermissionError("resume queue lease is missing or expired")
                run_id, job_kind, job_attempt_id, owner, token, expires_at = job
                if (
                    job_kind != "resume" or job_attempt_id != attempt_id
                    or owner != worker_id or token != lease_token
                ):
                    raise PermissionError("resume queue lease identity does not match")

                cursor.execute(
                    f"""
                    SELECT run_id, status, lease_expires_at, lease_owner, lease_token
                    FROM {self.attempts_table}
                    WHERE tenant_id = %s AND attempt_id = %s
                    FOR UPDATE
                    """,
                    (tenant_id, attempt_id),
                )
                attempt = cursor.fetchone()
                if attempt is None:
                    raise KeyError("browser resume attempt not found")
                (
                    attempt_run_id, status, previous_expiry,
                    previous_owner, previous_token,
                ) = attempt
                if attempt_run_id != run_id:
                    raise PermissionError("resume attempt is bound to a different run")
                if status not in {"queued", "claimed"}:
                    raise ValueError("browser resume attempt is not claimable")
                if status == "claimed":
                    if previous_expiry is None or not previous_owner or not previous_token:
                        raise ValueError("claimed browser resume attempt has incomplete lease identity")
                    # The locked queue row is the fencing authority. A different
                    # active queue token supersedes the old attempt token, including
                    # when the queue released/retried the job before its old expiry.
                    if previous_owner == worker_id and previous_token == lease_token:
                        raise PermissionError("browser resume attempt is already claimed by this lease")

                cursor.execute(
                    f"""
                    UPDATE {self.attempts_table}
                    SET status = 'claimed', lease_owner = %s, lease_token = %s,
                        lease_expires_at = %s, updated_at = NOW()
                    WHERE tenant_id = %s AND attempt_id = %s
                    """,
                    (worker_id, lease_token, expires_at, tenant_id, attempt_id),
                )

        result = self.get(tenant_id, attempt_id)
        if result is None:
            raise RuntimeError("claimed browser resume attempt could not be retrieved")
        return result

    def assert_active_lease(
        self,
        tenant_id: str,
        attempt_id: str,
        job_id: str,
        worker_id: str,
        lease_token: str,
    ) -> bool:
        """Revalidate the current queue and attempt fence before an action boundary.

        This short transaction is a point-in-time check, not an atomic lock held
        across a browser side effect. A future executor must also stop promptly
        on heartbeat loss and must not treat this check as permission to bypass
        current policy or manifest constraints.
        """
        for name, value in (
            ("tenant_id", tenant_id), ("attempt_id", attempt_id),
            ("job_id", job_id), ("worker_id", worker_id),
            ("lease_token", lease_token),
        ):
            self._identity(name, value)

        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT run_id, job_kind, attempt_id, lease_owner, lease_token
                    FROM {self.jobs_table}
                    WHERE tenant_id = %s AND job_id = %s
                      AND status = 'leased' AND lease_expires_at > NOW()
                    FOR SHARE
                    """,
                    (tenant_id, job_id),
                )
                job = cursor.fetchone()
                if job is None:
                    raise PermissionError("resume queue lease is missing or expired")
                run_id, job_kind, job_attempt_id, owner, token = job
                if (
                    job_kind != "resume" or job_attempt_id != attempt_id
                    or owner != worker_id or token != lease_token
                ):
                    raise PermissionError("resume queue lease identity does not match")

                cursor.execute(
                    f"""
                    SELECT run_id, status, lease_owner, lease_token, lease_expires_at
                    FROM {self.attempts_table}
                    WHERE tenant_id = %s AND attempt_id = %s
                    FOR SHARE
                    """,
                    (tenant_id, attempt_id),
                )
                attempt = cursor.fetchone()
                if attempt is None:
                    raise KeyError("browser resume attempt not found")
                attempt_run_id, status, attempt_owner, attempt_token, expires_at = attempt
                if (
                    attempt_run_id != run_id or status != "claimed"
                    or attempt_owner != worker_id or attempt_token != lease_token
                    or expires_at is None
                ):
                    raise PermissionError("resume attempt lease identity does not match")
                cursor.execute("SELECT %s > NOW()", (expires_at,))
                if not bool(cursor.fetchone()[0]):
                    raise PermissionError("resume attempt lease is expired")
        return True

    def derive_and_persist_cursor(
        self,
        tenant_id: str,
        attempt_id: str,
        *,
        job_id: str,
        worker_id: str,
        lease_token: str,
    ) -> Any:
        """Derive cursor only from authoritative PostgreSQL plan and event history.

        All event pages are loaded in sequence order. The derived cursor is then
        persisted through the transactionally fenced, immutable write path.
        This still does not authorize or execute the resumed browser action.
        """
        from agentproof.resume_cursor import build_trusted_resume_cursor

        if self.plan_store is None:
            raise RuntimeError("derive_and_persist_cursor requires an injected trusted plan_store")
        self.assert_active_lease(
            tenant_id, attempt_id, job_id, worker_id, lease_token
        )
        attempt = self.get(tenant_id, attempt_id)
        if attempt is None:
            raise KeyError("browser resume attempt not found")
        if (
            attempt.status != "claimed"
            or attempt.lease_owner != worker_id
            or attempt.lease_token != lease_token
        ):
            raise PermissionError("resume attempt is not claimed by this worker lease")

        plan = self.plan_store.load_plan(tenant_id, attempt.run_id)
        if (
            plan.plan_digest != attempt.plan_digest
            or plan.manifest_digest != attempt.manifest_digest
        ):
            raise PermissionError("authoritative plan or manifest digest differs from approved attempt")

        events: list[Any] = []
        after_sequence = 0
        for _ in range(20):
            page = self.run_store.list_events(
                tenant_id, attempt.run_id, after_sequence=after_sequence, limit=500
            )
            events.extend(page)
            if len(page) < 500:
                break
            after_sequence = page[-1].sequence
        else:
            raise ValueError("browser run event history exceeds the trusted cursor scan limit")

        checkpoint = {
            "index": attempt.step_index,
            "action": attempt.action,
            "resource": attempt.resource,
            "plan_digest": attempt.plan_digest,
            "manifest_digest": attempt.manifest_digest,
            "policy_revision": attempt.policy_revision,
        }
        cursor_value = build_trusted_resume_cursor(
            tenant_id=tenant_id,
            run_id=attempt.run_id,
            attempt_id=attempt_id,
            plan=plan,
            checkpoint=checkpoint,
            events=events,
        )
        return self.persist_cursor(
            cursor_value,
            job_id=job_id,
            worker_id=worker_id,
            lease_token=lease_token,
        )

    def persist_cursor(
        self,
        cursor_value: Any,
        *,
        job_id: str,
        worker_id: str,
        lease_token: str,
        cursors_table: str = "agentproof_browser_resume_cursors",
    ) -> Any:
        """Persist a derived cursor once, fenced by the exact active queue lease.

        The caller must derive the cursor from authoritative plan + event history.
        This method rechecks the attempt and lease and rejects any mismatch. The
        immutable cursor is not an execution grant; the future executor must
        revalidate policy, manifest consent, cancellation, deadline and budgets.
        """
        from agentproof.resume_cursor import (
            TrustedResumeCursor,
            canonical_resource,
            compute_resume_cursor_digest,
        )

        if not isinstance(cursor_value, TrustedResumeCursor):
            raise ValueError("cursor_value must be a TrustedResumeCursor")
        if not re.fullmatch(r"agentproof_[a-z0-9_]{1,40}", cursors_table):
            raise ValueError("cursors_table must be a safe agentproof_ SQL identifier")
        for name, value in (
            ("job_id", job_id), ("worker_id", worker_id), ("lease_token", lease_token)
        ):
            self._identity(name, value)
        for name, value in (
            ("plan_digest", cursor_value.plan_digest),
            ("manifest_digest", cursor_value.manifest_digest),
            ("policy_revision", cursor_value.policy_revision),
            ("checkpoint_digest", cursor_value.checkpoint_digest),
        ):
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError(f"{name} must be a lowercase SHA-256 digest")

        self._identity("tenant_id", cursor_value.tenant_id)
        self._identity("run_id", cursor_value.run_id)
        self._identity("attempt_id", cursor_value.attempt_id)
        if cursor_value.action == "browser.navigate":
            if cursor_value.bootstrap_url is not None:
                raise ValueError("navigation resume cursors cannot have a bootstrap URL")
        elif cursor_value.action == "browser.read":
            if (
                not isinstance(cursor_value.bootstrap_url, str)
                or canonical_resource(cursor_value.bootstrap_url) != cursor_value.resource
            ):
                raise ValueError("read-page resume cursor requires matching HTTPS bootstrap context")
        else:
            raise ValueError("resume cursor action is unsupported")
        expected_checkpoint_digest = compute_resume_cursor_digest(
            tenant_id=cursor_value.tenant_id,
            run_id=cursor_value.run_id,
            attempt_id=cursor_value.attempt_id,
            step_index=cursor_value.step_index,
            action=cursor_value.action,
            resource=cursor_value.resource,
            plan_digest=cursor_value.plan_digest,
            manifest_digest=cursor_value.manifest_digest,
            policy_revision=cursor_value.policy_revision,
        )
        if cursor_value.checkpoint_digest != expected_checkpoint_digest:
            raise PermissionError("resume cursor checkpoint digest is invalid")

        with self.run_store._tenant_connection(cursor_value.tenant_id) as connection:
            with connection.cursor() as db:
                db.execute(
                    f"""
                    SELECT run_id, job_kind, attempt_id, lease_owner, lease_token
                    FROM {self.jobs_table}
                    WHERE tenant_id = %s AND job_id = %s
                      AND status = 'leased' AND lease_expires_at > NOW()
                    FOR UPDATE
                    """,
                    (cursor_value.tenant_id, job_id),
                )
                job = db.fetchone()
                if job is None:
                    raise PermissionError("resume queue lease is missing or expired")
                run_id, job_kind, job_attempt_id, owner, token = job
                if (
                    job_kind != "resume" or job_attempt_id != cursor_value.attempt_id
                    or owner != worker_id or token != lease_token
                    or run_id != cursor_value.run_id
                ):
                    raise PermissionError("resume queue lease does not match cursor identity")

                db.execute(
                    f"""
                    SELECT run_id, step_index, action, resource, plan_digest,
                           manifest_digest, policy_revision, status, lease_owner,
                           lease_token, lease_expires_at
                    FROM {self.attempts_table}
                    WHERE tenant_id = %s AND attempt_id = %s
                    FOR UPDATE
                    """,
                    (cursor_value.tenant_id, cursor_value.attempt_id),
                )
                attempt = db.fetchone()
                if attempt is None:
                    raise KeyError("browser resume attempt not found")
                (
                    attempt_run_id, step_index, action, resource, plan_digest,
                    manifest_digest, policy_revision, status, attempt_owner,
                    attempt_token, expires_at,
                ) = attempt
                if (
                    attempt_run_id != cursor_value.run_id
                    or step_index != cursor_value.step_index
                    or action != cursor_value.action
                    or resource != cursor_value.resource
                    or plan_digest.strip() != cursor_value.plan_digest
                    or manifest_digest.strip() != cursor_value.manifest_digest
                    or policy_revision.strip() != cursor_value.policy_revision
                    or status != "claimed" or attempt_owner != worker_id
                    or attempt_token != lease_token or expires_at is None
                ):
                    raise PermissionError("resume attempt does not match the derived cursor or lease")
                db.execute("SELECT %s > NOW()", (expires_at,))
                if not bool(db.fetchone()[0]):
                    raise PermissionError("resume attempt lease is expired")

                db.execute(
                    f"""
                    SELECT status, cancel_requested
                    FROM {self.run_store.runs_table}
                    WHERE tenant_id = %s AND run_id = %s
                    FOR UPDATE
                    """,
                    (cursor_value.tenant_id, cursor_value.run_id),
                )
                run = db.fetchone()
                if run is None:
                    raise KeyError("browser run not found")
                if run[0] != "queued" or bool(run[1]):
                    raise PermissionError("cancelled or non-queued browser run cannot persist a resume cursor")

                db.execute(
                    f"""
                    INSERT INTO {cursors_table} (
                        tenant_id, attempt_id, run_id, step_index, action, resource,
                        bootstrap_url, plan_digest, manifest_digest, policy_revision,
                        checkpoint_digest
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, attempt_id) DO NOTHING
                    """,
                    (
                        cursor_value.tenant_id, cursor_value.attempt_id,
                        cursor_value.run_id, cursor_value.step_index,
                        cursor_value.action, cursor_value.resource,
                        cursor_value.bootstrap_url, cursor_value.plan_digest,
                        cursor_value.manifest_digest, cursor_value.policy_revision,
                        cursor_value.checkpoint_digest,
                    ),
                )
                db.execute(
                    f"""
                    SELECT tenant_id, attempt_id, run_id, step_index, action, resource,
                           bootstrap_url, plan_digest, manifest_digest, policy_revision,
                           checkpoint_digest
                    FROM {cursors_table}
                    WHERE tenant_id = %s AND attempt_id = %s
                    """,
                    (cursor_value.tenant_id, cursor_value.attempt_id),
                )
                stored = db.fetchone()
                expected = (
                    cursor_value.tenant_id, cursor_value.attempt_id, cursor_value.run_id,
                    cursor_value.step_index, cursor_value.action, cursor_value.resource,
                    cursor_value.bootstrap_url, cursor_value.plan_digest,
                    cursor_value.manifest_digest, cursor_value.policy_revision,
                    cursor_value.checkpoint_digest,
                )
                if stored is None or tuple(
                    item.strip() if isinstance(item, str) and index in {7, 8, 9, 10} else item
                    for index, item in enumerate(stored)
                ) != expected:
                    raise PermissionError("an immutable cursor already exists with different bindings")

        return cursor_value

    def load_cursor(
        self,
        tenant_id: str,
        attempt_id: str,
        *,
        cursors_table: str = "agentproof_browser_resume_cursors",
    ) -> Any | None:
        """Load immutable cursor evidence; callers must separately validate the active lease."""
        from agentproof.resume_cursor import (TrustedResumeCursor, canonical_resource, compute_resume_cursor_digest)

        self._identity("tenant_id", tenant_id)
        self._identity("attempt_id", attempt_id)
        if not re.fullmatch(r"agentproof_[a-z0-9_]{1,40}", cursors_table):
            raise ValueError("cursors_table must be a safe agentproof_ SQL identifier")
        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as db:
                db.execute(
                    f"""
                    SELECT run_id, step_index, action, resource, bootstrap_url,
                           plan_digest, manifest_digest, policy_revision, checkpoint_digest
                    FROM {cursors_table}
                    WHERE tenant_id = %s AND attempt_id = %s
                    """,
                    (tenant_id, attempt_id),
                )
                row = db.fetchone()
        if row is None:
            return None
        run_id, step_index, action, resource, bootstrap_url, plan_digest, manifest_digest, policy_revision, checkpoint_digest = row
        attempt = self.get(tenant_id, attempt_id)
        if attempt is None:
            raise KeyError("browser resume attempt not found")
        cursor_value = TrustedResumeCursor(
            tenant_id=tenant_id,
            run_id=run_id,
            attempt_id=attempt_id,
            step_index=step_index,
            action=action,
            resource=resource,
            bootstrap_url=bootstrap_url,
            plan_digest=plan_digest.strip(),
            manifest_digest=manifest_digest.strip(),
            policy_revision=policy_revision.strip(),
            checkpoint_digest=checkpoint_digest.strip(),
        )
        if (
            cursor_value.run_id != attempt.run_id
            or cursor_value.step_index != attempt.step_index
            or cursor_value.action != attempt.action
            or cursor_value.resource != attempt.resource
            or cursor_value.plan_digest != attempt.plan_digest
            or cursor_value.manifest_digest != attempt.manifest_digest
            or cursor_value.policy_revision != attempt.policy_revision
        ):
            raise PermissionError("persisted resume cursor no longer matches its attempt")
        expected_digest = compute_resume_cursor_digest(
            tenant_id=tenant_id,
            run_id=cursor_value.run_id,
            attempt_id=attempt_id,
            step_index=cursor_value.step_index,
            action=cursor_value.action,
            resource=cursor_value.resource,
            plan_digest=cursor_value.plan_digest,
            manifest_digest=cursor_value.manifest_digest,
            policy_revision=cursor_value.policy_revision,
        )
        if cursor_value.checkpoint_digest != expected_digest:
            raise PermissionError("persisted resume cursor checkpoint digest is invalid")
        if cursor_value.action == "browser.navigate":
            if cursor_value.bootstrap_url is not None:
                raise PermissionError("persisted navigation cursor has invalid bootstrap context")
        elif (
            cursor_value.action != "browser.read"
            or not isinstance(cursor_value.bootstrap_url, str)
            or canonical_resource(cursor_value.bootstrap_url) != cursor_value.resource
        ):
            raise PermissionError("persisted read cursor has invalid bootstrap context")
        return cursor_value

    def get(self, tenant_id: str, attempt_id: str) -> BrowserResumeAttempt | None:
        self._identity("tenant_id", tenant_id)
        self._identity("attempt_id", attempt_id)
        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT tenant_id, attempt_id, approval_id, run_id, request_digest,
                           step_index, action, resource, plan_digest, manifest_digest,
                           policy_revision, status, resumed_by, created_at, updated_at,
                           lease_owner, lease_token, lease_expires_at
                    FROM {self.attempts_table}
                    WHERE tenant_id = %s AND attempt_id = %s
                    """,
                    (tenant_id, attempt_id),
                )
                row = cursor.fetchone()
        return self._from_row(row) if row else None


    def consume_execution_grant(
        self,
        authorization: Any,
        *,
        job_id: str,
        worker_id: str,
        lease_token: str,
        grants_table: str = "agentproof_browser_resume_execution_grants",
        cursors_table: str = "agentproof_browser_resume_cursors",
    ) -> ConsumedBrowserExecutionGrant:
        """Atomically consume the single-use grant before the browser side effect.

        The trusted caller must first obtain authorization from
        validate_approved_browser_action using a fresh policy decision and
        authoritative approval evidence. This method binds that evidence to
        the immutable cursor, queued run, claimed attempt and exact active
        lease. A crash after consumption intentionally fails closed: the grant
        cannot be replayed, so this provides at-most-once authorization rather
        than exactly-once external browser execution.
        """
        from agentproof.approval_gate import ApprovalAuthorization

        if not isinstance(authorization, ApprovalAuthorization):
            raise ValueError("authorization must be a validated ApprovalAuthorization")
        for name, value in (
            ("job_id", job_id),
            ("worker_id", worker_id),
            ("lease_token", lease_token),
            ("tenant_id", authorization.tenant_id),
            ("run_id", authorization.run_id),
            ("attempt_id", authorization.attempt_id),
            ("resource", authorization.resource),
        ):
            self._identity(name, value)
        for name, value in (
            ("plan_digest", authorization.plan_digest),
            ("manifest_digest", authorization.manifest_digest),
            ("policy_revision", authorization.policy_revision),
            ("approval_digest", authorization.approval_digest),
        ):
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError(f"{name} must be a lowercase SHA-256 digest")
        if (
            isinstance(authorization.step_index, bool)
            or not isinstance(authorization.step_index, int)
            or authorization.step_index < 0
        ):
            raise ValueError("authorization step_index must be a non-negative integer")
        if authorization.action not in {"browser.navigate", "browser.read"}:
            raise ValueError("authorization action is not supported")
        for name, value in (("grants_table", grants_table), ("cursors_table", cursors_table)):
            if not isinstance(value, str) or not re.fullmatch(
                r"agentproof_[a-z0-9_]{1,48}", value
            ):
                raise ValueError(f"{name} must be a safe agentproof_ SQL identifier")

        with self.run_store._tenant_connection(authorization.tenant_id) as connection:
            with connection.cursor() as db:
                db.execute(
                    f"""
                    SELECT run_id, job_kind, attempt_id, lease_owner, lease_token
                    FROM {self.jobs_table}
                    WHERE tenant_id = %s AND job_id = %s
                      AND status = 'leased' AND lease_expires_at > NOW()
                    FOR UPDATE
                    """,
                    (authorization.tenant_id, job_id),
                )
                job = db.fetchone()
                if job is None:
                    raise PermissionError("resume execution queue lease is missing or expired")
                job_run_id, job_kind, job_attempt_id, owner, token = job
                if (
                    job_kind != "resume"
                    or job_attempt_id != authorization.attempt_id
                    or job_run_id != authorization.run_id
                    or owner != worker_id
                    or token != lease_token
                ):
                    raise PermissionError("resume execution lease does not match authorization")

                db.execute(
                    f"""
                    SELECT approval_id, request_digest, run_id, step_index, action,
                           resource, plan_digest, manifest_digest, policy_revision,
                           status, lease_owner, lease_token, lease_expires_at
                    FROM {self.attempts_table}
                    WHERE tenant_id = %s AND attempt_id = %s
                    FOR UPDATE
                    """,
                    (authorization.tenant_id, authorization.attempt_id),
                )
                attempt = db.fetchone()
                if attempt is None:
                    raise KeyError("browser resume attempt not found")
                (
                    approval_id, request_digest, attempt_run_id, step_index, action,
                    resource, plan_digest, manifest_digest, policy_revision, status,
                    attempt_owner, attempt_token, attempt_expires_at,
                ) = attempt
                if (
                    attempt_run_id != authorization.run_id
                    or step_index != authorization.step_index
                    or action != authorization.action
                    or resource != authorization.resource
                    or plan_digest.strip() != authorization.plan_digest
                    or manifest_digest.strip() != authorization.manifest_digest
                    or policy_revision.strip() != authorization.policy_revision
                    or status != "claimed"
                    or attempt_owner != worker_id
                    or attempt_token != lease_token
                    or attempt_expires_at is None
                ):
                    raise PermissionError("resume attempt does not match authorization or lease")

                # Do not trust a caller-constructed ApprovalAuthorization. Re-read
                # the immutable decision and bind its digest to the actual attempt.
                db.execute(
                    f"""
                    SELECT run_id, requested_by, step_index, action, resource,
                           request_digest, status, decided_by, plan_digest,
                           manifest_digest, policy_revision
                    FROM {self.approvals_table}
                    WHERE tenant_id = %s AND approval_id = %s
                    FOR UPDATE
                    """,
                    (authorization.tenant_id, approval_id),
                )
                approval = db.fetchone()
                if approval is None:
                    raise PermissionError("authoritative approved checkpoint is missing")
                (
                    approval_run_id, requested_by, approval_step_index, approval_action,
                    approval_resource, approval_request_digest, approval_status,
                    decided_by, approval_plan_digest, approval_manifest_digest,
                    approval_policy_revision,
                ) = approval
                if (
                    approval_run_id != authorization.run_id
                    or not isinstance(requested_by, str)
                    or not requested_by.strip()
                    or not isinstance(decided_by, str)
                    or not decided_by.strip()
                    or decided_by == requested_by
                    or approval_step_index != authorization.step_index
                    or approval_action != authorization.action
                    or approval_resource != authorization.resource
                    or approval_status != "approved"
                    or not isinstance(approval_request_digest, str)
                    or approval_request_digest.strip() != request_digest.strip()
                    or not isinstance(approval_plan_digest, str)
                    or approval_plan_digest.strip() != authorization.plan_digest
                    or not isinstance(approval_manifest_digest, str)
                    or approval_manifest_digest.strip() != authorization.manifest_digest
                    or not isinstance(approval_policy_revision, str)
                    or approval_policy_revision.strip() != authorization.policy_revision
                ):
                    raise PermissionError("authoritative approval does not match the execution grant")

                expected_request_digest = self._digest(
                    authorization.tenant_id,
                    authorization.run_id,
                    requested_by,
                    authorization.step_index,
                    authorization.action,
                    authorization.resource,
                    authorization.plan_digest,
                    authorization.manifest_digest,
                    authorization.policy_revision,
                )
                if request_digest.strip() != expected_request_digest:
                    raise PermissionError("authoritative approval request digest is invalid")
                approval_body = json.dumps(
                    {
                        "tenant_id": authorization.tenant_id,
                        "run_id": authorization.run_id,
                        "attempt_id": authorization.attempt_id,
                        "step_index": authorization.step_index,
                        "action": authorization.action,
                        "resource": authorization.resource,
                        "plan_digest": authorization.plan_digest,
                        "manifest_digest": authorization.manifest_digest,
                        "policy_revision": authorization.policy_revision,
                        "decided_by": decided_by,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
                expected_approval_digest = hashlib.sha256(
                    approval_body.encode("utf-8")
                ).hexdigest()
                if authorization.approval_digest != expected_approval_digest:
                    raise PermissionError("approval authorization digest is not backed by the stored decision")
                db.execute("SELECT %s > NOW()", (attempt_expires_at,))
                if not bool(db.fetchone()[0]):
                    raise PermissionError("resume execution attempt lease is expired")

                db.execute(
                    f"""
                    SELECT run_id, step_index, action, resource, plan_digest,
                           manifest_digest, policy_revision, checkpoint_digest
                    FROM {cursors_table}
                    WHERE tenant_id = %s AND attempt_id = %s
                    FOR UPDATE
                    """,
                    (authorization.tenant_id, authorization.attempt_id),
                )
                cursor_row = db.fetchone()
                if cursor_row is None:
                    raise PermissionError("trusted resume cursor is missing")
                (
                    cursor_run_id, cursor_step_index, cursor_action, cursor_resource,
                    cursor_plan_digest, cursor_manifest_digest,
                    cursor_policy_revision, checkpoint_digest,
                ) = cursor_row
                if (
                    cursor_run_id != authorization.run_id
                    or cursor_step_index != authorization.step_index
                    or cursor_action != authorization.action
                    or cursor_resource != authorization.resource
                    or cursor_plan_digest.strip() != authorization.plan_digest
                    or cursor_manifest_digest.strip() != authorization.manifest_digest
                    or cursor_policy_revision.strip() != authorization.policy_revision
                    or not isinstance(checkpoint_digest, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", checkpoint_digest.strip())
                ):
                    raise PermissionError("trusted cursor does not match the approved action")

                db.execute(
                    f"""
                    SELECT status, cancel_requested
                    FROM {self.run_store.runs_table}
                    WHERE tenant_id = %s AND run_id = %s
                    FOR UPDATE
                    """,
                    (authorization.tenant_id, authorization.run_id),
                )
                run = db.fetchone()
                if run is None:
                    raise KeyError("browser run not found")
                if run[0] not in {"queued", "running"} or bool(run[1]):
                    raise PermissionError("cancelled or inactive run cannot consume an execution grant")

                db.execute(
                    f"""
                    INSERT INTO {grants_table} (
                        tenant_id, attempt_id, run_id, step_index, action, resource,
                        plan_digest, manifest_digest, policy_revision, approval_digest,
                        checkpoint_digest, lease_owner, lease_token
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, attempt_id) DO NOTHING
                    RETURNING consumed_at
                    """,
                    (
                        authorization.tenant_id, authorization.attempt_id,
                        authorization.run_id, authorization.step_index,
                        authorization.action, authorization.resource,
                        authorization.plan_digest, authorization.manifest_digest,
                        authorization.policy_revision, authorization.approval_digest,
                        checkpoint_digest.strip(), worker_id, lease_token,
                    ),
                )
                consumed = db.fetchone()
                if consumed is None:
                    raise PermissionError("single-use browser execution grant was already consumed")

        return ConsumedBrowserExecutionGrant(
            tenant_id=authorization.tenant_id,
            attempt_id=authorization.attempt_id,
            run_id=authorization.run_id,
            step_index=authorization.step_index,
            action=authorization.action,
            resource=authorization.resource,
            approval_digest=authorization.approval_digest,
            checkpoint_digest=checkpoint_digest.strip(),
            lease_owner=worker_id,
            lease_token=lease_token,
            consumed_at=consumed[0],
        )


    def finish_attempt(
        self,
        tenant_id: str,
        attempt_id: str,
        *,
        job_id: str,
        worker_id: str,
        lease_token: str,
        outcome: str,
        error_code: str | None = None,
    ) -> Any:
        """Atomically finish a claimed resume attempt and its authoritative run.

        Only the exact, still-live queue lease may perform this transition.
        The run and attempt rows are locked in one tenant transaction; terminal
        state and audit events are committed together. Queue acknowledgement is
        deliberately separate and remains fenced by the queue's own token.
        """
        from agentproof.browser_runs import BrowserRunStatus

        for name, value in (
            ("tenant_id", tenant_id),
            ("attempt_id", attempt_id),
            ("job_id", job_id),
            ("worker_id", worker_id),
            ("lease_token", lease_token),
        ):
            self._identity(name, value)
        if outcome not in {"succeeded", "failed", "cancelled", "paused"}:
            raise ValueError("outcome must be succeeded, failed, cancelled, or paused")
        if error_code is not None and (
            not isinstance(error_code, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", error_code)
        ):
            raise ValueError("error_code must be a short non-sensitive identifier")
        target = {
            "succeeded": BrowserRunStatus.SUCCEEDED,
            "failed": BrowserRunStatus.FAILED,
            "cancelled": BrowserRunStatus.CANCELLED,
            "paused": BrowserRunStatus.AWAITING_APPROVAL,
        }[outcome]

        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT run_id, job_kind, attempt_id, lease_owner, lease_token
                    FROM {self.jobs_table}
                    WHERE tenant_id = %s AND job_id = %s
                      AND status = 'leased' AND lease_expires_at > NOW()
                    FOR UPDATE
                    """,
                    (tenant_id, job_id),
                )
                job = cursor.fetchone()
                if job is None:
                    raise PermissionError("resume queue lease is missing or expired")
                run_id, job_kind, job_attempt_id, owner, token = job
                if (
                    job_kind != "resume"
                    or job_attempt_id != attempt_id
                    or owner != worker_id
                    or token != lease_token
                ):
                    raise PermissionError("resume queue lease identity does not match")

                cursor.execute(
                    f"""
                    SELECT run_id, status, lease_owner, lease_token, lease_expires_at
                    FROM {self.attempts_table}
                    WHERE tenant_id = %s AND attempt_id = %s
                    FOR UPDATE
                    """,
                    (tenant_id, attempt_id),
                )
                attempt = cursor.fetchone()
                if attempt is None:
                    raise KeyError("browser resume attempt not found")
                attempt_run_id, attempt_status, attempt_owner, attempt_token, attempt_expiry = attempt
                if (
                    attempt_run_id != run_id
                    or attempt_status != "claimed"
                    or attempt_owner != worker_id
                    or attempt_token != lease_token
                    or attempt_expiry is None
                ):
                    raise PermissionError("resume attempt is not owned by the active worker lease")
                cursor.execute("SELECT %s > NOW()", (attempt_expiry,))
                if not bool(cursor.fetchone()[0]):
                    raise PermissionError("resume attempt lease is expired")

                cursor.execute(
                    f"""
                    SELECT status, cancel_requested
                    FROM {self.run_store.runs_table}
                    WHERE tenant_id = %s AND run_id = %s
                    FOR UPDATE
                    """,
                    (tenant_id, run_id),
                )
                run = cursor.fetchone()
                if run is None:
                    raise KeyError("browser run not found")
                current = BrowserRunStatus(run[0])
                cancel_requested = bool(run[1])
                allowed_current = {BrowserRunStatus.QUEUED, BrowserRunStatus.RUNNING}
                if target is BrowserRunStatus.AWAITING_APPROVAL:
                    allowed_current.add(BrowserRunStatus.AWAITING_APPROVAL)
                if current not in allowed_current:
                    raise ValueError("browser run is not in a state that can finish this resume attempt")
                if target is BrowserRunStatus.SUCCEEDED and current is not BrowserRunStatus.RUNNING:
                    raise ValueError("a resume attempt cannot succeed before execution starts")
                if target is BrowserRunStatus.AWAITING_APPROVAL and current is not BrowserRunStatus.AWAITING_APPROVAL:
                    raise ValueError("a paused resume attempt requires a durable approval checkpoint")
                if cancel_requested and target is not BrowserRunStatus.CANCELLED:
                    raise RuntimeError("run cancellation has been requested")
                if target is BrowserRunStatus.CANCELLED and not cancel_requested:
                    raise ValueError("cancelled outcome requires a durable cancellation request")

                now = datetime.now(UTC)
                attempt_target = (
                    "completed" if target is BrowserRunStatus.SUCCEEDED
                    else "paused" if target is BrowserRunStatus.AWAITING_APPROVAL
                    else "failed"
                )
                cursor.execute(
                    f"""
                    UPDATE {self.attempts_table}
                    SET status = %s, lease_owner = NULL, lease_token = NULL,
                        lease_expires_at = NULL, updated_at = %s
                    WHERE tenant_id = %s AND attempt_id = %s AND status = 'claimed'
                    """,
                    (attempt_target, now, tenant_id, attempt_id),
                )
                if int(cursor.rowcount) != 1:
                    raise RuntimeError("resume attempt changed while being finalized")
                if target is not BrowserRunStatus.AWAITING_APPROVAL:
                    cursor.execute(
                        f"""
                        UPDATE {self.run_store.runs_table}
                        SET status = %s, error = %s, updated_at = %s
                        WHERE tenant_id = %s AND run_id = %s AND status = %s
                        """,
                        (
                            target.value,
                            error_code if target is BrowserRunStatus.FAILED else None,
                            now,
                            tenant_id,
                            run_id,
                            current.value,
                        ),
                    )
                    if int(cursor.rowcount) != 1:
                        raise RuntimeError("browser run changed while being finalized")
                self.run_store._append_event(
                    cursor,
                    tenant_id,
                    run_id,
                    "approval.resume_attempt_finished",
                    {
                        "attempt_id": attempt_id,
                        "outcome": outcome,
                        "error_code": error_code,
                        "worker_id": worker_id,
                    },
                )
                if target is not BrowserRunStatus.AWAITING_APPROVAL:
                    self.run_store._append_event(
                        cursor,
                        tenant_id,
                        run_id,
                        "run.status_changed",
                        {
                            "from": current.value,
                            "to": target.value,
                            "error": error_code if target is BrowserRunStatus.FAILED else None,
                        },
                    )

        result = self.run_store.get_run(tenant_id, run_id)
        if result is None:
            raise RuntimeError("finished browser run could not be retrieved")
        return result
