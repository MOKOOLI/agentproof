"""Durable, platform-wide worker admission state.

The database is the authority shared by API and worker processes. Mutations
are exposed only through the separately mounted, platform-tenant-scoped
worker_control_api router with a trusted identity resolver and shared limiter.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class WorkerControlState:
    enabled: bool
    epoch: int
    reason: str | None
    updated_by: str
    updated_at: datetime


class PostgresWorkerControlStore:
    """Read and transactionally update the singleton worker control record.

    Configure worker processes with a read-only database role. Only a
    separately authorized platform-control component should call set_enabled.
    The migration deliberately does not grant privileges to runtime roles.
    """

    def __init__(self, dsn: str, *, connect_timeout: int = 10) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn must be a non-empty PostgreSQL connection string")
        if (
            isinstance(connect_timeout, bool)
            or not isinstance(connect_timeout, int)
            or not 1 <= connect_timeout <= 120
        ):
            raise ValueError("connect_timeout must be between 1 and 120")
        try:
            import psycopg
        except ImportError as exc:
            raise ImportError(
                "PostgresWorkerControlStore requires psycopg; install agentproof[postgres]"
            ) from exc
        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self._connect: Any = psycopg.connect

    @staticmethod
    def _from_row(row: tuple[Any, ...]) -> WorkerControlState:
        enabled, epoch, reason, updated_by, updated_at = row
        if not isinstance(enabled, bool) or isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
            raise RuntimeError("worker control record is invalid")
        if not isinstance(updated_by, str) or not updated_by.strip():
            raise RuntimeError("worker control actor is invalid")
        if not isinstance(updated_at, datetime) or updated_at.tzinfo is None:
            raise RuntimeError("worker control timestamp is invalid")
        return WorkerControlState(enabled, epoch, reason, updated_by, updated_at)

    def read_state(self) -> WorkerControlState:
        """Read the authoritative singleton state; DB errors propagate fail-closed."""
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT enabled, epoch, reason, updated_by, updated_at
                    FROM agentproof_worker_control WHERE control_id = 1"""
                )
                row = cursor.fetchone()
        if row is None:
            raise RuntimeError("worker control state is missing; apply migration 0016")
        return self._from_row(row)

    def set_enabled(
        self, enabled: bool, *, actor_id: str, reason: str | None = None
    ) -> WorkerControlState:
        """Atomically change admission state and append an immutable audit event."""
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        if not isinstance(actor_id, str) or not actor_id.strip() or len(actor_id) > 256:
            raise ValueError("actor_id must be a non-empty string of at most 256 characters")
        if reason is not None and (
            not isinstance(reason, str) or not reason.strip() or len(reason) > 500
        ):
            raise ValueError("reason must be a non-empty string of at most 500 characters")
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT enabled, epoch, reason, updated_by, updated_at
                    FROM agentproof_worker_control
                    WHERE control_id = 1 FOR UPDATE"""
                )
                row = cursor.fetchone()
                if row is None:
                    raise RuntimeError("worker control state is missing; apply migration 0016")
                current = self._from_row(row)
                if current.enabled == enabled:
                    return current
                cursor.execute(
                    """UPDATE agentproof_worker_control
                    SET enabled = %s, epoch = epoch + 1, reason = %s,
                        updated_by = %s, updated_at = NOW()
                    WHERE control_id = 1
                    RETURNING enabled, epoch, reason, updated_by, updated_at""",
                    (enabled, reason, actor_id),
                )
                updated_row = cursor.fetchone()
                if updated_row is None:
                    raise RuntimeError("worker control state update returned no row")
                updated = self._from_row(updated_row)
                cursor.execute(
                    """INSERT INTO agentproof_worker_control_events
                    (control_id, epoch, enabled, reason, actor_id)
                    VALUES (1, %s, %s, %s, %s)""",
                    (updated.epoch, updated.enabled, updated.reason, actor_id),
                )
        return updated
