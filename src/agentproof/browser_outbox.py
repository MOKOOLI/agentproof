"""Tenant-scoped transactional outbox dispatcher for browser jobs.

Normal run events and approval-resume attempts are dispatched in one database
transaction. Resume jobs are keyed by immutable attempt_id, never merely by
run_id, so a later approved checkpoint cannot collide with the original job.
"""
from __future__ import annotations

import re
import uuid
from typing import Any


class PostgresBrowserOutboxDispatcher:
    """Atomically publish normal and resume outbox rows into the leased queue."""

    def __init__(
        self,
        dsn: str,
        *,
        connect_timeout: int = 10,
        outbox_table: str = "agentproof_browser_outbox",
        resume_outbox_table: str = "agentproof_browser_resume_outbox",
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
        for name, value in (
            ("outbox_table", outbox_table),
            ("resume_outbox_table", resume_outbox_table),
            ("jobs_table", jobs_table),
        ):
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
        self.resume_outbox_table = resume_outbox_table
        self.jobs_table = jobs_table
        self._connect: Any = psycopg.connect

    def dispatch_pending(
        self,
        tenant_id: str,
        *,
        limit: int = 50,
        max_attempts: int = 3,
    ) -> int:
        """Dispatch up to limit events for one authenticated tenant.

        Both outbox types are locked with SKIP LOCKED and inserted into the
        matching partial-unique queue index before their outbox row is marked
        delivered. The transaction-local tenant identity is trusted server
        context, never a request-body value.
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
                    SELECT outbox.outbox_id, outbox.run_id
                    FROM {self.outbox_table} AS outbox
                    WHERE outbox.tenant_id = %s AND outbox.status = 'pending'
                      AND outbox.available_at <= NOW()
                      AND EXISTS (
                          SELECT 1
                          FROM agentproof_browser_plans AS plan
                          WHERE plan.tenant_id = outbox.tenant_id
                            AND plan.run_id = outbox.run_id
                      )
                    ORDER BY outbox.available_at, outbox.created_at, outbox.outbox_id
                    FOR UPDATE OF outbox SKIP LOCKED
                    LIMIT %s
                    """,
                    (tenant_id, limit),
                )
                for outbox_id, run_id in cursor.fetchall():
                    cursor.execute(
                        f"""
                        INSERT INTO {self.jobs_table} (
                            job_id, tenant_id, run_id, status, max_attempts,
                            available_at, job_kind, attempt_id
                        ) VALUES (%s, %s, %s, 'pending', %s, NOW(), 'run', NULL)
                        ON CONFLICT (tenant_id, run_id)
                            WHERE job_kind = 'run' DO NOTHING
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
                        raise RuntimeError("browser outbox event changed while being dispatched")
                    dispatched += 1

                remaining = limit - dispatched
                if remaining:
                    cursor.execute(
                        f"""
                        SELECT outbox_id, attempt_id, run_id
                        FROM {self.resume_outbox_table}
                        WHERE tenant_id = %s AND status = 'pending'
                          AND available_at <= NOW()
                        ORDER BY available_at, created_at, outbox_id
                        FOR UPDATE SKIP LOCKED
                        LIMIT %s
                        """,
                        (tenant_id, remaining),
                    )
                    for outbox_id, attempt_id, run_id in cursor.fetchall():
                        cursor.execute(
                            f"""
                            INSERT INTO {self.jobs_table} (
                                job_id, tenant_id, run_id, status, max_attempts,
                                available_at, job_kind, attempt_id
                            ) VALUES (%s, %s, %s, 'pending', %s, NOW(), 'resume', %s)
                            ON CONFLICT (tenant_id, attempt_id)
                                WHERE job_kind = 'resume' DO NOTHING
                            """,
                            (
                                uuid.uuid4().hex, tenant_id, run_id,
                                max_attempts, attempt_id,
                            ),
                        )
                        cursor.execute(
                            f"""
                            UPDATE {self.resume_outbox_table}
                            SET status = 'delivered', attempts = attempts + 1,
                                updated_at = NOW()
                            WHERE tenant_id = %s AND outbox_id = %s
                              AND status = 'pending'
                            """,
                            (tenant_id, outbox_id),
                        )
                        if int(cursor.rowcount) != 1:
                            raise RuntimeError(
                                "browser resume outbox event changed while being dispatched"
                            )
                        dispatched += 1
        return dispatched
