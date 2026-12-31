"""Tenant/user-scoped fixed-window API rate limiting.

The PostgreSQL implementation is the multi-process authority for hosted APIs.
SQLite is intended for local development and tests only.
"""
from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


DEFAULT_RATE_LIMITS: dict[str, tuple[int, int]] = {
    "browser.run.create": (10, 60),
    "browser.run.cancel": (30, 60),
    "browser.approval.request": (20, 60),
    "browser.approval.decide": (30, 60),
    "browser.run.resume": (10, 60),
    "worker.control": (10, 60),
}


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int


def _validate_identity(tenant_id: str, user_id: str) -> None:
    for name, value in (("tenant_id", tenant_id), ("user_id", user_id)):
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise ValueError(f"{name} must be a non-empty string of at most 256 characters")


def _validate_limits(limits: Mapping[str, tuple[int, int]]) -> dict[str, tuple[int, int]]:
    validated: dict[str, tuple[int, int]] = {}
    for bucket, pair in limits.items():
        if not isinstance(bucket, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", bucket):
            raise ValueError("rate-limit bucket must be a lowercase identifier")
        if (
            not isinstance(pair, tuple)
            or len(pair) != 2
            or isinstance(pair[0], bool)
            or not isinstance(pair[0], int)
            or not 1 <= pair[0] <= 100_000
            or isinstance(pair[1], bool)
            or not isinstance(pair[1], int)
            or not 1 <= pair[1] <= 86_400
        ):
            raise ValueError("rate-limit values must be (limit, window_seconds)")
        validated[bucket] = pair
    return validated


def _decision(count: int, limit: int, window_start: datetime, now: datetime, window: int) -> RateLimitDecision:
    retry_after = max(1, math.ceil((window_start + timedelta(seconds=window) - now).total_seconds()))
    return RateLimitDecision(
        allowed=count <= limit,
        limit=limit,
        remaining=max(0, limit - count),
        retry_after_seconds=retry_after,
    )


class SQLiteBrowserRateLimiter:
    """Local-only fixed-window rate limiter backed by SQLite transactions."""

    def __init__(
        self,
        database: str | Path,
        *,
        limits: Mapping[str, tuple[int, int]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.database = str(database)
        self.limits = _validate_limits(limits or DEFAULT_RATE_LIMITS)
        self.clock = clock or (lambda: datetime.now(UTC))
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS agentproof_api_rate_limits (
                    tenant_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    bucket TEXT NOT NULL,
                    window_started_at INTEGER NOT NULL,
                    request_count INTEGER NOT NULL CHECK (request_count > 0),
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, user_id, bucket, window_started_at)
                )"""
            )
            connection.execute(
                """CREATE INDEX IF NOT EXISTS idx_agentproof_api_rate_limits_tenant_updated
                ON agentproof_api_rate_limits(tenant_id, updated_at)"""
            )
            connection.commit()

    def check(self, tenant_id: str, user_id: str, bucket: str) -> RateLimitDecision:
        _validate_identity(tenant_id, user_id)
        if bucket not in self.limits:
            raise ValueError("unknown rate-limit bucket")
        limit, window = self.limits[bucket]
        now = self.clock()
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise ValueError("rate-limit clock must return an offset-aware datetime")
        now = now.astimezone(UTC)
        epoch = int(now.timestamp())
        window_epoch = epoch // window * window
        window_start = datetime.fromtimestamp(window_epoch, UTC)
        with closing(sqlite3.connect(self.database, timeout=10.0)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "DELETE FROM agentproof_api_rate_limits "
                    "WHERE tenant_id=? AND updated_at < ?",
                    (tenant_id, (now - timedelta(days=2)).isoformat()),
                )
                row = connection.execute(
                    """INSERT INTO agentproof_api_rate_limits (
                        tenant_id, user_id, bucket, window_started_at,
                        request_count, updated_at
                    ) VALUES (?, ?, ?, ?, 1, ?)
                    ON CONFLICT (tenant_id, user_id, bucket, window_started_at)
                    DO UPDATE SET
                        request_count = MIN(agentproof_api_rate_limits.request_count + 1, ?),
                        updated_at = excluded.updated_at
                    RETURNING request_count""",
                    (
                        tenant_id, user_id, bucket, window_epoch, now.isoformat(),
                        limit + 1,
                    ),
                ).fetchone()
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        if row is None:
            raise RuntimeError("rate-limit counter could not be retrieved")
        return _decision(int(row[0]), limit, window_start, now, window)


class PostgresBrowserRateLimiter:
    """PostgreSQL-backed fixed-window limiter safe across API processes."""

    def __init__(
        self,
        dsn: str,
        *,
        connect_timeout: int = 10,
        limits: Mapping[str, tuple[int, int]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn must be a non-empty PostgreSQL connection string")
        if isinstance(connect_timeout, bool) or not isinstance(connect_timeout, int) or not 1 <= connect_timeout <= 120:
            raise ValueError("connect_timeout must be between 1 and 120")
        try:
            import psycopg
        except ImportError as exc:
            raise ImportError(
                "PostgresBrowserRateLimiter requires psycopg; install agentproof[postgres]"
            ) from exc
        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self._connect: Any = psycopg.connect
        self.limits = _validate_limits(limits or DEFAULT_RATE_LIMITS)
        self.clock = clock or (lambda: datetime.now(UTC))

    def check(self, tenant_id: str, user_id: str, bucket: str) -> RateLimitDecision:
        _validate_identity(tenant_id, user_id)
        if bucket not in self.limits:
            raise ValueError("unknown rate-limit bucket")
        limit, window = self.limits[bucket]
        now = self.clock()
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise ValueError("rate-limit clock must return an offset-aware datetime")
        now = now.astimezone(UTC)
        epoch = int(now.timestamp())
        window_start = datetime.fromtimestamp(epoch // window * window, UTC)
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('agentproof.tenant_id', %s, true)",
                    (tenant_id,),
                )
                cursor.execute(
                    """DELETE FROM agentproof_api_rate_limits
                    WHERE tenant_id=%s AND updated_at < %s""",
                    (tenant_id, now - timedelta(days=2)),
                )
                cursor.execute(
                    """INSERT INTO agentproof_api_rate_limits (
                        tenant_id, user_id, bucket, window_started_at,
                        request_count, updated_at
                    ) VALUES (%s, %s, %s, %s, 1, %s)
                    ON CONFLICT (tenant_id, user_id, bucket, window_started_at)
                    DO UPDATE SET
                        request_count = LEAST(
                            agentproof_api_rate_limits.request_count + 1, %s
                        ),
                        updated_at = EXCLUDED.updated_at
                    RETURNING request_count""",
                    (
                        tenant_id, user_id, bucket, window_start, now, limit + 1,
                    ),
                )
                row = cursor.fetchone()
        if row is None:
            raise RuntimeError("rate-limit counter could not be retrieved")
        return _decision(int(row[0]), limit, window_start, now, window)
