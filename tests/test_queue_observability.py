from __future__ import annotations

import os
from uuid import uuid4

import psycopg
import pytest

from agentproof.queue_observability import ObservablePostgresBrowserJobQueue

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="PostgreSQL integration DSN not configured")


def make_queue() -> tuple[ObservablePostgresBrowserJobQueue, str]:
    assert DSN is not None
    table = f"agentproof_stats_{uuid4().hex[:16]}"
    with psycopg.connect(DSN) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                CREATE TABLE {table} (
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
                    CHECK (
                        (job_kind = 'run' AND attempt_id IS NULL)
                        OR (job_kind = 'resume' AND attempt_id IS NOT NULL)
                    ),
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
                f"CREATE UNIQUE INDEX {table}_run_unique_idx "
                f"ON {table} (tenant_id, run_id) WHERE job_kind = 'run'"
            )
            cursor.execute(
                f"CREATE UNIQUE INDEX {table}_resume_unique_idx "
                f"ON {table} (tenant_id, attempt_id) WHERE job_kind = 'resume'"
            )
            cursor.execute(
                f"CREATE INDEX {table}_claim_idx ON {table} (available_at, created_at) "
                "WHERE status = 'pending'"
            )
            cursor.execute(
                f"CREATE INDEX {table}_claim_kind_idx "
                f"ON {table} (job_kind, available_at, created_at) "
                "WHERE status = 'pending'"
            )
            cursor.execute(
                f"CREATE INDEX {table}_lease_idx ON {table} (lease_expires_at) "
                "WHERE status = 'leased'"
            )
    return ObservablePostgresBrowserJobQueue(DSN, table_name=table), table

def drop_table(table: str) -> None:
    assert DSN is not None
    with psycopg.connect(DSN) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS {table} CASCADE")


def test_queue_stats_empty_snapshot_has_zero_counts_and_no_ages() -> None:
    queue, table = make_queue()
    try:
        stats = queue.stats()
        counts = (stats.pending, stats.leased, stats.succeeded, stats.dead)
        assert counts == (0, 0, 0, 0)
        assert stats.run_pending == stats.resume_pending == stats.expired_leases == 0
        assert stats.oldest_pending_seconds is None
        assert stats.oldest_run_pending_seconds is None
        assert stats.oldest_resume_pending_seconds is None
    finally:
        drop_table(table)


def test_queue_stats_aggregate_without_exposing_tenant_dimensions() -> None:
    assert DSN is not None
    queue, table = make_queue()
    try:
        run = queue.enqueue("tenant-secret-a", "run-secret-a")
        resume = queue.enqueue_resume(
            "tenant-secret-b", "run-secret-b", "attempt-secret-b"
        )
        leased = queue.claim("worker", job_kind="run")
        assert leased is not None and leased.job_id == run.job_id

        with psycopg.connect(DSN) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE {table} SET available_at = NOW() - INTERVAL '30 seconds' "
                    "WHERE job_id = %s",
                    (resume.job_id,),
                )
                cursor.execute(
                    f"UPDATE {table} SET lease_expires_at = NOW() - INTERVAL '1 second' "
                    "WHERE job_id = %s",
                    (leased.job_id,),
                )

        stats = queue.stats()
        assert stats.pending == 1
        assert stats.leased == 1
        assert stats.run_pending == 0
        assert stats.resume_pending == 1
        assert stats.expired_leases == 1
        assert stats.oldest_pending_seconds is not None
        assert stats.oldest_resume_pending_seconds is not None
        assert stats.oldest_resume_pending_seconds >= 25
        assert stats.oldest_run_pending_seconds is None
        assert "tenant_id" not in stats.__dataclass_fields__
        assert "run_id" not in stats.__dataclass_fields__
    finally:
        drop_table(table)
