"""Audited PostgreSQL-backed emergency browser-execution switch.

Runtime API and worker credentials are read-only. Only a separate operations
credential should call set_enabled().
"""
from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any


class PostgresBrowserExecutionGate:
    """Read the global execution flag or change it with an audited ops role."""

    FLAG_KEY = "browser_execution_enabled"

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
                "PostgresBrowserExecutionGate requires psycopg; install agentproof[postgres]"
            ) from exc
        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self._connect: Any = psycopg.connect

    def is_enabled(self) -> bool:
        """Fail closed when the flag row is absent or the authority is unavailable."""
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT enabled FROM agentproof_control_plane_flags WHERE flag_key=%s",
                    (self.FLAG_KEY,),
                )
                row = cursor.fetchone()
        return bool(row[0]) if row is not None else False

    def set_enabled(self, enabled: bool, *, actor_id: str, reason: str) -> bool:
        """Update the flag and append an immutable audit event in one transaction.

        This operation requires the separate operations database role. API and
        worker roles intentionally have SELECT-only access to the flag.
        """
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        if not isinstance(actor_id, str) or not actor_id.strip() or len(actor_id) > 256:
            raise ValueError("actor_id must be a non-empty string of at most 256 characters")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
            raise ValueError("reason must contain between 1 and 1000 characters")
        controls = r"[\x00-\x08\x0b\x0c\x0e-\x1f]"
        if re.search(controls, actor_id) or re.search(controls, reason):
            raise ValueError("actor_id and reason cannot contain control characters")

        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT enabled FROM agentproof_control_plane_flags "
                    "WHERE flag_key=%s FOR UPDATE",
                    (self.FLAG_KEY,),
                )
                row = cursor.fetchone()
                if row is None:
                    raise RuntimeError("browser execution flag is missing; refusing to create it")
                previous = bool(row[0])
                cursor.execute(
                    """UPDATE agentproof_control_plane_flags
                    SET enabled=%s, updated_at=%s, updated_by=%s, reason=%s
                    WHERE flag_key=%s""",
                    (enabled, datetime.now(UTC), actor_id, reason.strip(), self.FLAG_KEY),
                )
                cursor.execute(
                    """INSERT INTO agentproof_control_plane_flag_events (
                        event_id, flag_key, previous_enabled, enabled, actor_id, reason
                    ) VALUES (%s, %s, %s, %s, %s, %s)""",
                    (
                        uuid.uuid4(), self.FLAG_KEY, previous, enabled,
                        actor_id, reason.strip(),
                    ),
                )
        return enabled
