from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from agentproof.browser_outbox import PostgresBrowserOutboxDispatcher
from agentproof.postgres_browser_runs import PostgresBrowserRunStore

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="PostgreSQL integration DSN not configured")

MIGRATION = (
    Path(__file__).parents[1] / "migrations" / "0001_browser_control_plane.sql"
)


def test_browser_control_plane_migration_is_idempotent_and_outbox_is_atomic() -> None:
    assert DSN is not None
    schema = f"agentproof_migration_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        migration_sql = MIGRATION.read_text(encoding="utf-8")
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(migration_sql)
                cursor.execute(migration_sql)
                cursor.execute(
                    """
                    CREATE TABLE agentproof_browser_jobs (
                        job_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        max_attempts INTEGER NOT NULL,
                        available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        lease_owner TEXT,
                        lease_token TEXT,
                        lease_expires_at TIMESTAMPTZ,
                        last_error TEXT,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (tenant_id, run_id)
                    )
                    """
                )

        run_store = PostgresBrowserRunStore(scoped_dsn)
        run_a = run_store.create_run("tenant-a", "user-1", "research", "1.0.0")
        run_b = run_store.create_run("tenant-b", "user-2", "research", "1.0.0")
        assert run_a.status.value == "queued"
        assert run_b.status.value == "queued"

        dispatcher = PostgresBrowserOutboxDispatcher(scoped_dsn)
        assert dispatcher.dispatch_pending("tenant-a") == 1
        assert dispatcher.dispatch_pending("tenant-a") == 0

        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT tenant_id, run_id, status
                    FROM agentproof_browser_jobs
                    ORDER BY tenant_id
                    """
                )
                jobs = cursor.fetchall()
                assert len(jobs) == 1
                assert jobs[0] == ("tenant-a", run_a.run_id, "pending")
                cursor.execute(
                    """
                    SELECT tenant_id, run_id, status
                    FROM agentproof_browser_outbox
                    ORDER BY tenant_id
                    """
                )
                assert cursor.fetchall() == [
                    ("tenant-a", run_a.run_id, "delivered"),
                    ("tenant-b", run_b.run_id, "pending"),
                ]
                cursor.execute(
                    """
                    SELECT event_type, payload->>'agent_slug'
                    FROM agentproof_browser_run_events
                    WHERE tenant_id = %s AND run_id = %s
                    """,
                    ("tenant-a", run_a.run_id),
                )
                assert cursor.fetchone() == ("run.created", "research")
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
