"""Durable, tenant-scoped human approval records for browser runs.

Approval decisions are evidence only: they do not themselves resume a worker or
override a policy decision. A worker must re-authorize before executing anything.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast

from agentproof.browser_runs import BrowserRunStatus, SQLiteBrowserRunStore

ApprovalStatus = Literal["pending", "approved", "denied"]


@dataclass(frozen=True, slots=True)
class BrowserApproval:
    approval_id: str
    tenant_id: str
    run_id: str
    requested_by: str
    step_index: int
    action: str
    resource: str
    request_digest: str
    status: ApprovalStatus
    created_at: str
    decided_at: str | None
    decided_by: str | None
    reason: str | None
    plan_digest: str | None = None
    manifest_digest: str | None = None
    policy_revision: str | None = None


class SQLiteBrowserApprovalStore:
    """Persist approval evidence in the same file-backed DB as browser runs."""

    def __init__(self, run_store: SQLiteBrowserRunStore) -> None:
        if not isinstance(run_store, SQLiteBrowserRunStore):
            raise TypeError("run_store must be a SQLiteBrowserRunStore")
        self.run_store = run_store
        self.database = run_store.database
        with closing(self._connect()) as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS agentproof_browser_approvals (
                    approval_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    requested_by TEXT NOT NULL,
                    step_index INTEGER NOT NULL CHECK (step_index >= 0),
                    action TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    request_digest TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'denied')),
                    created_at TEXT NOT NULL,
                    decided_at TEXT,
                    decided_by TEXT,
                    reason TEXT,
                    plan_digest TEXT,
                    manifest_digest TEXT,
                    policy_revision TEXT,
                    FOREIGN KEY (run_id) REFERENCES agentproof_browser_runs(run_id)
                );
                CREATE INDEX IF NOT EXISTS idx_agentproof_approval_run
                    ON agentproof_browser_approvals(tenant_id, run_id, created_at);
                """
            )
            columns = {
                row[1] for row in connection.execute(
                    "PRAGMA table_info(agentproof_browser_approvals)"
                ).fetchall()
            }
            for column in ("plan_digest", "manifest_digest", "policy_revision"):
                if column not in columns:
                    connection.execute(
                        f"ALTER TABLE agentproof_browser_approvals ADD COLUMN {column} TEXT"
                    )

    def _connect(self) -> sqlite3.Connection:
        return self.run_store._connect()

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
        if not isinstance(row[4], int):
            raise ValueError("stored browser approval step index is invalid")
        required = (0, 1, 2, 3, 5, 6, 7, 9)
        if any(not isinstance(row[index], str) for index in required):
            raise ValueError("stored browser approval row contains invalid text fields")
        if row[8] not in ("pending", "approved", "denied"):
            raise ValueError("stored browser approval status is invalid")
        if any(value is not None and not isinstance(value, str) for value in row[10:16]):
            raise ValueError("stored browser approval decision or binding fields are invalid")
        for index in (13, 14, 15):
            value = row[index]
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError("stored browser approval binding digest is malformed")
                if len(value) != 64 or any(
                    char not in "0123456789abcdef" for char in value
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
            request_digest=cast(str, row[7]),
            status=row[8],
            created_at=cast(str, row[9]),
            decided_at=cast(str | None, row[10]),
            decided_by=cast(str | None, row[11]),
            reason=cast(str | None, row[12]),
            plan_digest=cast(str | None, row[13]),
            manifest_digest=cast(str | None, row[14]),
            policy_revision=cast(str | None, row[15]),
        )

    def request(
        self, tenant_id: str, run_id: str, requested_by: str, *,
        step_index: int, action: str, resource: str,
    ) -> BrowserApproval:
        for name, value in (("tenant_id", tenant_id), ("run_id", run_id),
                            ("requested_by", requested_by), ("action", action),
                            ("resource", resource)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if isinstance(step_index, bool) or not isinstance(step_index, int) or step_index < 0:
            raise ValueError("step_index must be a non-negative integer")
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            run_row = connection.execute(
                """SELECT created_by, status, cancel_requested FROM agentproof_browser_runs
                   WHERE tenant_id = ? AND run_id = ?""",
                (tenant_id, run_id),
            ).fetchone()
            if run_row is None:
                connection.rollback()
                raise KeyError("browser run not found")
            if run_row[0] != requested_by:
                connection.rollback()
                raise PermissionError("only the run creator may request browser approval")
            if (
                BrowserRunStatus(run_row[1]) is not BrowserRunStatus.AWAITING_APPROVAL
                or bool(run_row[2])
            ):
                connection.rollback()
                raise ValueError("browser run must be awaiting approval and not cancelled")
            checkpoint_row = connection.execute(
                """SELECT payload_json FROM agentproof_browser_run_events
                   WHERE tenant_id = ? AND run_id = ?
                     AND event_type = 'worker.approval_required'
                   ORDER BY sequence DESC LIMIT 1""",
                (tenant_id, run_id),
            ).fetchone()
            if checkpoint_row is None:
                connection.rollback()
                raise ValueError("durable browser approval checkpoint is missing")
            checkpoint = json.loads(checkpoint_row[0])
            if checkpoint.get("index") != step_index or checkpoint.get("action") != action or checkpoint.get("resource") != resource:
                connection.rollback()
                raise ValueError("approval request does not match the durable browser checkpoint")
            bindings = {
                "plan_digest": checkpoint.get("plan_digest"),
                "manifest_digest": checkpoint.get("manifest_digest"),
                "policy_revision": checkpoint.get("policy_revision"),
            }
            for field, value in bindings.items():
                if not isinstance(value, str) or len(value) != 64 or any(
                    char not in "0123456789abcdef" for char in value
                ):
                    connection.rollback()
                    raise ValueError(f"checkpoint {field} is missing or malformed")
            digest = self._digest(
                tenant_id, run_id, requested_by, step_index, action, resource,
                bindings["plan_digest"], bindings["manifest_digest"],
                bindings["policy_revision"],
            )
            existing = connection.execute(
                """SELECT approval_id, tenant_id, run_id, requested_by, step_index,
                          action, resource, request_digest, status, created_at,
                          decided_at, decided_by, reason, plan_digest,
                          manifest_digest, policy_revision
                   FROM agentproof_browser_approvals
                   WHERE tenant_id = ? AND run_id = ? AND request_digest = ?
                   ORDER BY created_at DESC LIMIT 1""",
                (tenant_id, run_id, digest),
            ).fetchone()
            if existing is not None:
                connection.commit()
                return self._from_row(existing)
            approval_id = uuid.uuid4().hex
            created_at = datetime.now(UTC).isoformat()
            connection.execute(
                """INSERT INTO agentproof_browser_approvals
                   (approval_id, tenant_id, run_id, requested_by, step_index, action,
                    resource, request_digest, status, created_at, plan_digest,
                    manifest_digest, policy_revision)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)""",
                (approval_id, tenant_id, run_id, requested_by, step_index,
                 action, resource, digest, created_at, bindings["plan_digest"],
                 bindings["manifest_digest"], bindings["policy_revision"]),
            )
            self.run_store._append_event(
                connection, tenant_id, run_id, "approval.requested",
                {"approval_id": approval_id, "step_index": step_index,
                 "action": action, "request_digest": digest},
            )
            connection.commit()
        result = self.get(tenant_id, approval_id)
        if result is None:
            raise RuntimeError("created approval could not be retrieved")
        return result

    def get(self, tenant_id: str, approval_id: str) -> BrowserApproval | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """SELECT approval_id, tenant_id, run_id, requested_by, step_index,
                          action, resource, request_digest, status, created_at,
                          decided_at, decided_by, reason, plan_digest,
                          manifest_digest, policy_revision
                   FROM agentproof_browser_approvals
                   WHERE tenant_id = ? AND approval_id = ?""",
                (tenant_id, approval_id),
            ).fetchone()
        return self._from_row(row) if row else None

    def list_for_run(self, tenant_id: str, run_id: str) -> tuple[BrowserApproval, ...]:
        if self.run_store.get_run(tenant_id, run_id) is None:
            return ()
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT approval_id, tenant_id, run_id, requested_by, step_index,
                          action, resource, request_digest, status, created_at,
                          decided_at, decided_by, reason, plan_digest,
                          manifest_digest, policy_revision
                   FROM agentproof_browser_approvals
                   WHERE tenant_id = ? AND run_id = ? ORDER BY created_at, approval_id""",
                (tenant_id, run_id),
            ).fetchall()
        return tuple(self._from_row(row) for row in rows)

    def decide(
        self, tenant_id: str, approval_id: str, decided_by: str, *,
        decision: Literal["approved", "denied"], expected_request_digest: str,
        reason: str | None = None,
    ) -> BrowserApproval:
        if not isinstance(decided_by, str) or not decided_by.strip():
            raise ValueError("decided_by must be a non-empty string")
        if decision not in ("approved", "denied"):
            raise ValueError("decision must be approved or denied")
        if not isinstance(expected_request_digest, str) or len(expected_request_digest) != 64:
            raise ValueError("expected_request_digest must be a SHA-256 hex digest")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 1000):
            raise ValueError("reason must be a string of at most 1000 characters")
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT approval_id, tenant_id, run_id, requested_by, step_index,
                          action, resource, request_digest, status, created_at,
                          decided_at, decided_by, reason, plan_digest,
                          manifest_digest, policy_revision
                   FROM agentproof_browser_approvals
                   WHERE tenant_id = ? AND approval_id = ?""",
                (tenant_id, approval_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError("browser approval not found")
            approval = self._from_row(row)
            if approval.status != "pending":
                connection.rollback()
                raise ValueError("approval has already been decided")
            if approval.request_digest != expected_request_digest:
                connection.rollback()
                raise ValueError("approval request digest does not match")
            run_row = connection.execute(
                """SELECT status, cancel_requested FROM agentproof_browser_runs
                   WHERE tenant_id = ? AND run_id = ?""",
                (tenant_id, approval.run_id),
            ).fetchone()
            if (
                run_row is None
                or BrowserRunStatus(run_row[0]) is not BrowserRunStatus.AWAITING_APPROVAL
                or bool(run_row[1])
            ):
                connection.rollback()
                raise ValueError("browser run is no longer awaiting approval")
            if approval.requested_by == decided_by:
                connection.rollback()
                raise PermissionError("requester cannot approve their own browser action")
            now = datetime.now(UTC).isoformat()
            connection.execute(
                """UPDATE agentproof_browser_approvals
                   SET status = ?, decided_at = ?, decided_by = ?, reason = ?
                   WHERE tenant_id = ? AND approval_id = ? AND status = 'pending'""",
                (decision, now, decided_by, reason, tenant_id, approval_id),
            )
            self.run_store._append_event(
                connection, tenant_id, approval.run_id, "approval.decided",
                {"approval_id": approval_id, "decision": decision,
                 "decided_by": decided_by, "request_digest": approval.request_digest},
            )
            connection.commit()
        result = self.get(tenant_id, approval_id)
        if result is None:
            raise RuntimeError("decided approval could not be retrieved")
        return result
