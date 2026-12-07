from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from agentproof.browser_outbox import PostgresBrowserOutboxDispatcher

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
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO agentproof_browser_runs (
                        tenant_id, run_id, created_by, agent_slug, agent_version,
                        status, max_actions, max_duration_seconds, max_page_chars
                    ) VALUES
                        ('tenant-a', 'run-1', 'user-1', 'research', '1.0.0',
                         'queued', 10, 300, 12000),
                        ('tenant-b', 'run-2', 'user-2', 'research', '1.0.0',
                         'queued', 10, 300, 12000)
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO agentproof_browser_outbox (
                        outbox_id, tenant_id, run_id, event_type
                    ) VALUES
                        ('outbox-1', 'tenant-a', 'run-1', 'browser.run.requested'),
                        ('outbox-2', 'tenant-b', 'run-2', 'browser.run.requested')
                    """
                )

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
                assert cursor.fetchall() == [("tenant-a", "run-1", "pending")]
                cursor.execute(
                    """
                    SELECT tenant_id, run_id, status
                    FROM agentproof_browser_outbox
                    ORDER BY tenant_id
                    """
                )
                assert cursor.fetchall() == [
                    ("tenant-a", "run-1", "delivered"),
                    ("tenant-b", "run-2", "pending"),
                ]
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
