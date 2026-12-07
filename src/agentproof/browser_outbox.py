"""Tenant-scoped transactional outbox dispatcher for browser jobs.

The dispatcher moves only tenant/run references. It inserts the queue row and
marks the outbox event delivered in one PostgreSQL transaction, so a crash
cannot leave a delivered event without its corresponding queue row.
"""
from __future__ import annotations

import re
import uuid
from typing import Any


class PostgresBrowserOutboxDispatcher:
    """Atomically publish pending outbox rows into the leased browser queue."""

    def __init__(
        self,
        dsn: str,
        *,
        connect_timeout: int = 10,
        outbox_table: str = "agentproof_browser_outbox",
        jobs_table: str = "agentproof_browser_jobs",
    ) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn must be a non-empty PostgreSQL connection string")
        if (
            isinstance(connect_timeout, bool)
            or not isinstance(connect_timeout, int)
            or connect_timeout <= 0
        ):
            raise ValueError("connect_timeout must be a positive integer")
        for name, value in (("outbox_table", outbox_table), ("jobs_table", jobs_table)):
            if not isinstance(value, str) or not re.fullmatch(
                r"agentproof_[a-z0-9_]{1,40}", value
            ):
                raise ValueError(
                    f"{name} must start with agentproof_ and contain lowercase SQL identifier characters"
                )
        try:
            import psycopg
        except ImportError as exc:
            raise ImportError(
                "PostgresBrowserOutboxDispatcher requires psycopg; install agentproof[postgres]"
            ) from exc
        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self.outbox_table = outbox_table
        self.jobs_table = jobs_table
        self._connect: Any = psycopg.connect

    def dispatch_pending(
        self,
        tenant_id: str,
        *,
        limit: int = 50,
        max_attempts: int = 3,
    ) -> int:
        """Dispatch up to limit pending events for one authenticated tenant.

        Tenant context is transaction-local and must come from the trusted
        server identity, never from an untrusted browser or request payload.
        """
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id must be a non-empty string")
        for name, value, maximum in (
            ("limit", limit, 500),
            ("max_attempts", max_attempts, 100),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
                raise ValueError(f"{name} must be an integer between 1 and {maximum}")

        dispatched = 0
        with self._connect(
            self.dsn, connect_timeout=self.connect_timeout
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('agentproof.tenant_id', %s, true)",
                    (tenant_id,),
                )
                cursor.execute(
                    f"""
                    SELECT outbox_id, run_id
                    FROM {self.outbox_table}
                    WHERE tenant_id = %s AND status = 'pending'
                      AND available_at <= NOW()
                    ORDER BY available_at, created_at, outbox_id
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                    """,
                    (tenant_id, limit),
                )
                rows = cursor.fetchall()
                for outbox_id, run_id in rows:
                    cursor.execute(
                        f"""
                        INSERT INTO {self.jobs_table} (
                            job_id, tenant_id, run_id, status, max_attempts,
                            available_at
                        ) VALUES (%s, %s, %s, 'pending', %s, NOW())
                        ON CONFLICT (tenant_id, run_id) DO NOTHING
                        """,
                        (uuid.uuid4().hex, tenant_id, run_id, max_attempts),
                    )
                    cursor.execute(
                        f"""
                        UPDATE {self.outbox_table}
                        SET status = 'delivered', attempts = attempts + 1,
                            lease_owner = NULL, lease_token = NULL,
                            lease_expires_at = NULL, updated_at = NOW()
                        WHERE tenant_id = %s AND outbox_id = %s
                          AND status = 'pending'
                        """,
                        (tenant_id, outbox_id),
                    )
                    if int(cursor.rowcount) != 1:
                        raise RuntimeError("outbox event changed while being dispatched")
                    dispatched += 1
        return dispatched
