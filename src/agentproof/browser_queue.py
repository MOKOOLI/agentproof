"""PostgreSQL-backed leased queue for distributed browser-run workers.

This queue stores only tenant/run references. Browser plans, credentials, and
page content must remain in their dedicated stores and must never be queue data.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal


class TenantQueueLimitExceeded(RuntimeError):
    """Raised when a tenant reaches its configured active queue-job limit."""


@dataclass(frozen=True, slots=True)
class BrowserJob:
    job_id: str
    tenant_id: str
    run_id: str
    status: str
    attempts: int
    max_attempts: int
    available_at: datetime
    lease_owner: str | None
    lease_token: str | None
    lease_expires_at: datetime | None
    last_error: str | None
    job_kind: str = "run"
    attempt_id: str | None = None


class PostgresBrowserJobQueue:
    """A PostgreSQL queue using row locks, SKIP LOCKED, and fenced leases."""

    def __init__(
        self,
        dsn: str,
        *,
        connect_timeout: int = 10,
        table_name: str = "agentproof_browser_jobs",
    ) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn must be a non-empty PostgreSQL connection string")
        if (
            isinstance(connect_timeout, bool)
            or not isinstance(connect_timeout, int)
            or connect_timeout <= 0
        ):
            raise ValueError("connect_timeout must be a positive integer")
        if not isinstance(table_name, str) or not re.fullmatch(r"agentproof_[a-z0-9_]{1,40}", table_name):
            raise ValueError("table_name must start with agentproof_ and contain only lowercase SQL identifier characters")
        try:
            import psycopg
        except ImportError as exc:
            raise ImportError(
                "PostgresBrowserJobQueue requires psycopg; install agentproof[postgres]"
            ) from exc
        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self.table_name = table_name
        self._connect: Any = psycopg.connect
        with self._connect(dsn, connect_timeout=connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self.table_name} (
                        job_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (
                            status IN ('pending', 'leased', 'succeeded', 'dead')
                        ),
                        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                        max_attempts INTEGER NOT NULL CHECK (max_attempts > 0),
                        available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        lease_owner TEXT,
                        lease_token TEXT,
                        lease_expires_at TIMESTAMPTZ,
                        last_error TEXT,
                        job_kind TEXT NOT NULL DEFAULT 'run'
                            CHECK (job_kind IN ('run', 'resume')),
                        attempt_id TEXT,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        CHECK ((job_kind = 'run' AND attempt_id IS NULL)
                            OR (job_kind = 'resume' AND attempt_id IS NOT NULL)),
                        CHECK (
                            (status = 'leased' AND lease_owner IS NOT NULL
                             AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
                            OR
                            (status <> 'leased' AND lease_owner IS NULL
                             AND lease_token IS NULL AND lease_expires_at IS NULL)
                        )
                    )
                    """
                )
                cursor.execute(
                    f"ALTER TABLE {self.table_name} ADD COLUMN IF NOT EXISTS "
                    "job_kind TEXT NOT NULL DEFAULT 'run'"
                )
                cursor.execute(
                    f"ALTER TABLE {self.table_name} ADD COLUMN IF NOT EXISTS attempt_id TEXT"
                )
                cursor.execute(
                    f"ALTER TABLE {self.table_name} DROP CONSTRAINT IF EXISTS "
                    f"{self.table_name}_tenant_id_run_id_key"
                )
                cursor.execute(
                    f"""
                    CREATE UNIQUE INDEX IF NOT EXISTS {table_name}_run_unique_idx
                    ON {self.table_name} (tenant_id, run_id)
                    WHERE job_kind = 'run'
                    """
                )
                cursor.execute(
                    f"""
                    CREATE UNIQUE INDEX IF NOT EXISTS {table_name}_resume_unique_idx
                    ON {self.table_name} (tenant_id, attempt_id)
                    WHERE job_kind = 'resume'
                    """
                )
                cursor.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS {table_name}_claim_idx
                    ON {table_name} (available_at, created_at)
                    WHERE status = 'pending'
                    """
                )
                cursor.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS {table_name}_claim_kind_idx
                    ON {table_name} (job_kind, available_at, created_at)
                    WHERE status = 'pending'
                    """
                )
                cursor.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS {table_name}_lease_idx
                    ON {table_name} (lease_expires_at)
                    WHERE status = 'leased'
                    """
                )

    @staticmethod
    def _positive_int(name: str, value: int, maximum: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
            raise ValueError(f"{name} must be an integer between 1 and {maximum}")

    def _from_row(self, row: tuple[Any, ...]) -> BrowserJob:
        return BrowserJob(*row)

    @staticmethod
    def _validate_tenant_limit(tenant_max_active: int | None) -> None:
        if tenant_max_active is not None:
            PostgresBrowserJobQueue._positive_int(
                "tenant_max_active", tenant_max_active, 100_000
            )

    @staticmethod
    def _lock_tenant_admission(cursor: Any, tenant_id: str) -> None:
        """Serialize quota-bearing admissions for one tenant within this transaction."""
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (tenant_id,),
        )

    def _check_tenant_capacity(
        self, cursor: Any, tenant_id: str, tenant_max_active: int
    ) -> None:
        cursor.execute(
            f"""
            SELECT COUNT(*) FROM {self.table_name}
            WHERE tenant_id = %s AND status IN ('pending', 'leased')
            """,
            (tenant_id,),
        )
        active_count = int(cursor.fetchone()[0])
        if active_count >= tenant_max_active:
            raise TenantQueueLimitExceeded(
                "tenant active browser-job limit reached"
            )

    @staticmethod
    def _validate_lease_identity(job_id: str, worker_id: str, lease_token: str) -> None:
        for name, value in (("job_id", job_id), ("worker_id", worker_id), ("lease_token", lease_token)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")

    def enqueue(
        self,
        tenant_id: str,
        run_id: str,
        *,
        max_attempts: int = 3,
        available_at: datetime | None = None,
        tenant_max_active: int | None = None,
    ) -> BrowserJob:
        for name, value in (("tenant_id", tenant_id), ("run_id", run_id)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        self._positive_int("max_attempts", max_attempts, 100)
        self._validate_tenant_limit(tenant_max_active)
        if available_at is not None and (
            available_at.tzinfo is None or available_at.utcoffset() is None
        ):
            raise ValueError("available_at must be timezone-aware")
        job_id = uuid.uuid4().hex
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                if tenant_max_active is not None:
                    self._lock_tenant_admission(cursor, tenant_id)
                    cursor.execute(
                        f"""
                        SELECT job_id, tenant_id, run_id, status, attempts, max_attempts,
                               available_at, lease_owner, lease_token, lease_expires_at, last_error,
                               job_kind, attempt_id
                        FROM {self.table_name}
                        WHERE tenant_id = %s AND run_id = %s AND job_kind = 'run'
                        """,
                        (tenant_id, run_id),
                    )
                    existing = cursor.fetchone()
                    if existing is not None:
                        return self._from_row(existing)
                    self._check_tenant_capacity(cursor, tenant_id, tenant_max_active)
                cursor.execute(
                    f"""
                    INSERT INTO {self.table_name}
                        (job_id, tenant_id, run_id, status, max_attempts, available_at, job_kind)
                    VALUES (%s, %s, %s, 'pending', %s, COALESCE(%s, NOW()), 'run')
                    ON CONFLICT (tenant_id, run_id) WHERE job_kind = 'run' DO NOTHING
                    """,
                    (job_id, tenant_id, run_id, max_attempts, available_at),
                )
                cursor.execute(
                    f"""
                    SELECT job_id, tenant_id, run_id, status, attempts, max_attempts,
                           available_at, lease_owner, lease_token, lease_expires_at, last_error,
                           job_kind, attempt_id
                    FROM {self.table_name}
                    WHERE tenant_id = %s AND run_id = %s AND job_kind = 'run'
                    """,
                    (tenant_id, run_id),
                )
                row = cursor.fetchone()
        if row is None:
            raise RuntimeError("enqueued browser job could not be retrieved")
        return self._from_row(row)

    def enqueue_resume(
        self,
        tenant_id: str,
        run_id: str,
        attempt_id: str,
        *,
        max_attempts: int = 3,
        available_at: datetime | None = None,
        tenant_max_active: int | None = None,
    ) -> BrowserJob:
        """Enqueue one distinct job per immutable approved resume attempt."""
        for name, value in (
            ("tenant_id", tenant_id), ("run_id", run_id), ("attempt_id", attempt_id)
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        self._positive_int("max_attempts", max_attempts, 100)
        self._validate_tenant_limit(tenant_max_active)
        if available_at is not None and (
            available_at.tzinfo is None or available_at.utcoffset() is None
        ):
            raise ValueError("available_at must be timezone-aware")
        job_id = uuid.uuid4().hex
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                if tenant_max_active is not None:
                    self._lock_tenant_admission(cursor, tenant_id)
                    cursor.execute(
                        f"""
                        SELECT job_id, tenant_id, run_id, status, attempts, max_attempts,
                               available_at, lease_owner, lease_token, lease_expires_at,
                               last_error, job_kind, attempt_id
                        FROM {self.table_name}
                        WHERE tenant_id = %s AND attempt_id = %s AND job_kind = 'resume'
                        """,
                        (tenant_id, attempt_id),
                    )
                    existing = cursor.fetchone()
                    if existing is not None:
                        return self._from_row(existing)
                    self._check_tenant_capacity(cursor, tenant_id, tenant_max_active)
                cursor.execute(
                    f"""
                    INSERT INTO {self.table_name} (
                        job_id, tenant_id, run_id, status, max_attempts,
                        available_at, job_kind, attempt_id
                    ) VALUES (%s, %s, %s, 'pending', %s, COALESCE(%s, NOW()), 'resume', %s)
                    ON CONFLICT (tenant_id, attempt_id) WHERE job_kind = 'resume' DO NOTHING
                    """,
                    (job_id, tenant_id, run_id, max_attempts, available_at, attempt_id),
                )
                cursor.execute(
                    f"""
                    SELECT job_id, tenant_id, run_id, status, attempts, max_attempts,
                           available_at, lease_owner, lease_token, lease_expires_at,
                           last_error, job_kind, attempt_id
                    FROM {self.table_name}
                    WHERE tenant_id = %s AND attempt_id = %s AND job_kind = 'resume'
                    """,
                    (tenant_id, attempt_id),
                )
                row = cursor.fetchone()
        if row is None:
            raise RuntimeError("enqueued browser resume job could not be retrieved")
        return self._from_row(row)

    def claim(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        job_kind: Literal["run", "resume"] | None = None,
    ) -> BrowserJob | None:
        """Claim the next eligible job, optionally isolating a worker pool by kind."""
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string")
        if job_kind not in (None, "run", "resume"):
            raise ValueError("job_kind must be 'run', 'resume', or None")
        self._positive_int("lease_seconds", lease_seconds, 3600)
        lease_token = uuid.uuid4().hex
        kind_filter = " AND job_kind = %s" if job_kind is not None else ""
        parameters = ((job_kind,) if job_kind is not None else ()) + (
            worker_id, lease_token, lease_seconds
        )
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    WITH candidate AS (
                        SELECT job_id
                        FROM {self.table_name}
                        WHERE status = 'pending' AND available_at <= NOW(){kind_filter}
                        ORDER BY available_at, created_at, job_id
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1
                    )
                    UPDATE {self.table_name} AS jobs
                    SET status = 'leased',
                        attempts = jobs.attempts + 1,
                        lease_owner = %s,
                        lease_token = %s,
                        lease_expires_at = NOW() + (%s * INTERVAL '1 second'),
                        updated_at = NOW()
                    FROM candidate
                    WHERE jobs.job_id = candidate.job_id
                    RETURNING jobs.job_id, jobs.tenant_id, jobs.run_id, jobs.status,
                              jobs.attempts, jobs.max_attempts, jobs.available_at,
                              jobs.lease_owner, jobs.lease_token,
                              jobs.lease_expires_at, jobs.last_error,
                              jobs.job_kind, jobs.attempt_id
                    """,
                    parameters,
                )
                row = cursor.fetchone()
        return self._from_row(row) if row else None

    def heartbeat(
        self,
        job_id: str,
        worker_id: str,
        lease_token: str,
        *,
        lease_seconds: int = 60,
    ) -> bool:
        self._validate_lease_identity(job_id, worker_id, lease_token)
        self._positive_int("lease_seconds", lease_seconds, 3600)
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    UPDATE {self.table_name}
                    SET lease_expires_at = NOW() + (%s * INTERVAL '1 second'),
                        updated_at = NOW()
                    WHERE job_id = %s AND status = 'leased'
                      AND lease_owner = %s AND lease_token = %s
                      AND lease_expires_at > NOW()
                    """,
                    (lease_seconds, job_id, worker_id, lease_token),
                )
                return int(cursor.rowcount) == 1

    def acknowledge(self, job_id: str, worker_id: str, lease_token: str) -> bool:
        self._validate_lease_identity(job_id, worker_id, lease_token)
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    UPDATE {self.table_name}
                    SET status = 'succeeded', lease_owner = NULL, lease_token = NULL,
                        lease_expires_at = NULL, updated_at = NOW()
                    WHERE job_id = %s AND status = 'leased'
                      AND lease_owner = %s AND lease_token = %s
                      AND lease_expires_at > NOW()
                    """,
                    (job_id, worker_id, lease_token),
                )
                return int(cursor.rowcount) == 1

    def fail(
        self,
        job_id: str,
        worker_id: str,
        lease_token: str,
        *,
        error: str,
        retryable: bool = True,
        retry_delay_seconds: int = 5,
    ) -> bool:
        self._validate_lease_identity(job_id, worker_id, lease_token)
        if not isinstance(error, str) or not error.strip() or len(error) > 500:
            raise ValueError("error must be a non-empty string of at most 500 characters")
        if not isinstance(retryable, bool):
            raise ValueError("retryable must be a boolean")
        self._positive_int("retry_delay_seconds", retry_delay_seconds, 86_400)
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    UPDATE {self.table_name}
                    SET status = CASE
                            WHEN %s AND attempts < max_attempts THEN 'pending'
                            ELSE 'dead'
                        END,
                        available_at = CASE
                            WHEN %s AND attempts < max_attempts
                            THEN NOW() + (%s * INTERVAL '1 second')
                            ELSE available_at
                        END,
                        lease_owner = NULL, lease_token = NULL,
                        lease_expires_at = NULL, last_error = %s, updated_at = NOW()
                    WHERE job_id = %s AND status = 'leased'
                      AND lease_owner = %s AND lease_token = %s
                      AND lease_expires_at > NOW()
                    """,
                    (
                        retryable, retryable, retry_delay_seconds, error,
                        job_id, worker_id, lease_token,
                    ),
                )
                return int(cursor.rowcount) == 1

    def reap_expired(self, *, batch_size: int = 100) -> int:
        """Recover at most one bounded batch of expired leases.

        SKIP LOCKED allows multiple reapers to work concurrently without
        blocking each other or holding an unbounded set of queue rows.
        Call repeatedly until zero is returned to drain a backlog.
        """
        self._positive_int("batch_size", batch_size, 10_000)
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    WITH expired AS (
                        SELECT job_id
                        FROM {self.table_name}
                        WHERE status = 'leased' AND lease_expires_at <= NOW()
                        ORDER BY lease_expires_at, job_id
                        FOR UPDATE SKIP LOCKED
                        LIMIT %s
                    )
                    UPDATE {self.table_name} AS jobs
                    SET status = CASE
                            WHEN jobs.attempts < jobs.max_attempts THEN 'pending'
                            ELSE 'dead'
                        END,
                        available_at = NOW(),
                        lease_owner = NULL, lease_token = NULL,
                        lease_expires_at = NULL,
                        last_error = COALESCE(jobs.last_error, 'worker_lease_expired'),
                        updated_at = NOW()
                    FROM expired
                    WHERE jobs.job_id = expired.job_id
                    RETURNING jobs.job_id
                    """,
                    (batch_size,),
                )
                return len(cursor.fetchall())

    def get(self, tenant_id: str, run_id: str) -> BrowserJob | None:
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT job_id, tenant_id, run_id, status, attempts, max_attempts,
                           available_at, lease_owner, lease_token, lease_expires_at, last_error,
                           job_kind, attempt_id
                    FROM {self.table_name}
                    WHERE tenant_id = %s AND run_id = %s AND job_kind = 'run'
                    """,
                    (tenant_id, run_id),
                )
                row = cursor.fetchone()
        return self._from_row(row) if row else None

    def get_resume(self, tenant_id: str, attempt_id: str) -> BrowserJob | None:
        """Fetch a resume job by its tenant-scoped immutable attempt ID."""
        for name, value in (("tenant_id", tenant_id), ("attempt_id", attempt_id)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT job_id, tenant_id, run_id, status, attempts, max_attempts,
                           available_at, lease_owner, lease_token, lease_expires_at,
                           last_error, job_kind, attempt_id
                    FROM {self.table_name}
                    WHERE tenant_id = %s AND attempt_id = %s AND job_kind = 'resume'
                    """,
                    (tenant_id, attempt_id),
                )
                row = cursor.fetchone()
        return self._from_row(row) if row else None
