"""Durable PostgreSQL control plane for platform-wide worker admission.

The read path is suitable for worker runtime credentials. The write path must
be exposed only to trusted platform operators after external admin
authentication/authorization; this module intentionally adds no public API.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any


class WorkerControlConflict(RuntimeError):
    """Raised when a control update uses a stale epoch."""


@dataclass(frozen=True, slots=True)
class WorkerControlState:
    enabled: bool
    epoch: int
    reason: str | None
    updated_by: str
    updated_at: datetime


class PostgresWorkerControlStore:
    """Read and update the singleton worker control state using PostgreSQL CAS.

    Worker processes should use a SELECT-only database role. The mutating
    method requires a separate trusted platform-control credential. Disabling
    admission increments the epoch and terminally fences every active queue
    lease in the same transaction; those jobs are never blindly requeued.
    """

    def __init__(self, dsn: str, *, connect_timeout: int = 10) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn must be a non-empty PostgreSQL connection string")
        if (
            isinstance(connect_timeout, bool)
            or not isinstance(connect_timeout, int)
            or connect_timeout <= 0
        ):
            raise ValueError("connect_timeout must be a positive integer")
        try:
            import psycopg
        except ImportError as exc:
            raise ImportError(
                "PostgresWorkerControlStore requires psycopg; install agentproof[postgres]"
            ) from exc
        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self._connect: Any = psycopg.connect
        with self._connect(dsn, connect_timeout=connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT to_regclass('agentproof_worker_control')")
                row = cursor.fetchone()
                if row is None or row[0] is None:
                    raise RuntimeError(
                        "worker control schema is missing; apply ordered AgentProof migrations"
                    )

    @staticmethod
    def _state(row: tuple[Any, ...]) -> WorkerControlState:
        return WorkerControlState(
            enabled=bool(row[0]),
            epoch=int(row[1]),
            reason=row[2],
            updated_by=str(row[3]),
            updated_at=row[4],
        )

    @staticmethod
    def _validate_actor(actor: str) -> None:
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 256:
            raise ValueError("actor must contain 1 to 256 characters")

    @staticmethod
    def _validate_reason(reason: str | None) -> None:
        if reason is not None and (
            not isinstance(reason, str) or len(reason) > 500
        ):
            raise ValueError("reason must be null or at most 500 characters")

    def read_state(self) -> WorkerControlState:
        """Read the current state; database errors propagate (fail closed)."""
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT enabled, epoch, reason, updated_by, updated_at
                    FROM agentproof_worker_control WHERE control_id = 1
                    """
                )
                row = cursor.fetchone()
        if row is None:
            raise RuntimeError("worker control singleton row is missing")
        return self._state(row)

    def set_enabled(
        self,
        enabled: bool,
        *,
        actor: str,
        reason: str | None,
        expected_epoch: int,
    ) -> WorkerControlState:
        """Change admission with compare-and-swap and append-only audit.

        The caller must authenticate and authorize actor as a platform
        administrator before invoking this method. expected_epoch prevents
        stale operator sessions from overwriting a newer control decision.
        """
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        self._validate_actor(actor)
        self._validate_reason(reason)
        if (
            isinstance(expected_epoch, bool)
            or not isinstance(expected_epoch, int)
            or expected_epoch < 1
        ):
            raise ValueError("expected_epoch must be a positive integer")

        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT enabled, epoch, reason, updated_by, updated_at
                    FROM agentproof_worker_control
                    WHERE control_id = 1
                    FOR UPDATE
                    """
                )
                row = cursor.fetchone()
                if row is None:
                    raise RuntimeError("worker control singleton row is missing")
                current = self._state(row)
                if current.epoch != expected_epoch:
                    raise WorkerControlConflict(
                        f"worker control epoch changed from {expected_epoch} to {current.epoch}"
                    )
                if current.enabled == enabled and current.reason == reason:
                    return current

                next_epoch = current.epoch + 1
                cursor.execute(
                    """
                    UPDATE agentproof_worker_control
                    SET enabled = %s, epoch = %s, reason = %s,
                        updated_by = %s, updated_at = NOW()
                    WHERE control_id = 1
                    """,
                    (enabled, next_epoch, reason, actor),
                )
                if not enabled:
                    # Revoke active leases atomically. Uncertain external
                    # side effects are terminally fenced, never auto-retried.
                    cursor.execute(
                        """
                        UPDATE agentproof_browser_jobs
                        SET status = 'dead',
                            lease_owner = NULL,
                            lease_token = NULL,
                            lease_expires_at = NULL,
                            last_error = 'worker_control_disabled',
                            updated_at = NOW()
                        WHERE status = 'leased'
                        """
                    )
                cursor.execute(
                    """
                    INSERT INTO agentproof_worker_control_events
                        (event_id, epoch, enabled, reason, actor)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (uuid.uuid4().hex, next_epoch, enabled, reason, actor),
                )
                cursor.execute(
                    """
                    SELECT enabled, epoch, reason, updated_by, updated_at
                    FROM agentproof_worker_control WHERE control_id = 1
                    """
                )
                updated = cursor.fetchone()
        if updated is None:
            raise RuntimeError("worker control state disappeared after update")
        return self._state(updated)
