from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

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
    try:
        migration_sql = MIGRATION.read_text(encoding="utf-8")
        with psycopg.connect(DSN) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'SET search_path TO "{schema}"')
                cursor.execute(migration_sql)
                cursor.execute(migration_sql)
                connection.commit()
                cursor.execute(
                    """
                    INSERT INTO agentproof_browser_runs (
                        tenant_id, run_id, created_by, agent_slug, agent_version,
                        status, max_actions, max_duration_seconds, max_page_chars
                    ) VALUES ('tenant-a', 'run-1', 'user-1', 'research', '1.0.0',
                              'queued', 10, 300, 12000)
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO agentproof_browser_outbox (
                        outbox_id, tenant_id, run_id, event_type
                    ) VALUES ('outbox-1', 'tenant-a', 'run-1', 'browser.run.requested')
                    """
                )
                cursor.execute(
                    """
                    SELECT r.run_id, o.status
                    FROM agentproof_browser_runs r
                    JOIN agentproof_browser_outbox o
                      ON o.tenant_id = r.tenant_id AND o.run_id = r.run_id
                    WHERE r.tenant_id = 'tenant-a' AND r.run_id = 'run-1'
                    """
                )
                assert cursor.fetchone() == ("run-1", "pending")
            connection.rollback()

        with psycopg.connect(DSN) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'SET search_path TO "{schema}"')
                cursor.execute("SELECT COUNT(*) FROM agentproof_browser_runs")
                assert cursor.fetchone() == (0,)
                cursor.execute("SELECT COUNT(*) FROM agentproof_browser_outbox")
                assert cursor.fetchone() == (0,)
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
