from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from agentproof.browser_worker import BrowserStep
from agentproof.postgres_browser_plans import PostgresBrowserPlanStore
from agentproof.postgres_browser_runs import PostgresBrowserRunStore

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="PostgreSQL integration DSN not configured")
ROOT = Path(__file__).parents[1]


def test_postgres_browser_plan_is_immutable_tenant_scoped_and_digest_bound() -> None:
    assert DSN is not None
    schema = f"agentproof_plans_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute((ROOT / "migrations/0001_browser_control_plane.sql").read_text())
                cursor.execute((ROOT / "migrations/0003_browser_plans.sql").read_text())
        runs = PostgresBrowserRunStore(scoped_dsn)
        plans = PostgresBrowserPlanStore(scoped_dsn)
        run = runs.create_run(
            "tenant-a", "user-a", "read-only-helper", "1.0.0"
        )
        digest = "a" * 64
        steps = (BrowserStep("navigate", "https://example.com"), BrowserStep("read_page"))
        stored = plans.save_plan(
            "tenant-a", run.run_id, steps,
            authenticated_user_id="user-a", expected_manifest_digest=digest,
        )
        loaded = plans.load_plan("tenant-a", run.run_id)
        assert loaded == stored
        assert loaded.steps == steps
        assert loaded.manifest_digest == digest
        with pytest.raises(KeyError, match="not found"):
            plans.load_plan("tenant-b", run.run_id)
        with pytest.raises(PermissionError, match="run creator"):
            plans.save_plan(
                "tenant-a", run.run_id, steps,
                authenticated_user_id="attacker", expected_manifest_digest=digest,
            )
        with pytest.raises(ValueError, match="HTTPS"):
            plans.save_plan(
                "tenant-a", run.run_id, (BrowserStep("navigate", "http://example.com"),),
                authenticated_user_id="user-a", expected_manifest_digest=digest,
            )
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                with pytest.raises(psycopg.Error, match="immutable"):
                    cursor.execute(
                        "UPDATE agentproof_browser_plans SET plan_digest=%s "
                        "WHERE tenant_id=%s AND run_id=%s",
                        ("b" * 64, "tenant-a", run.run_id),
                    )
                connection.rollback()
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
