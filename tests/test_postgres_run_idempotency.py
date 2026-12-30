from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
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


def test_concurrent_identical_run_requests_create_only_one_run() -> None:
    assert DSN is not None
    schema = f"agentproof_idempotency_race_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                for migration in (
                    "0001_browser_control_plane.sql",
                    "0003_browser_plans.sql",
                    "0014_browser_run_idempotency.sql",
                ):
                    cursor.execute(
                        (ROOT / "migrations" / migration).read_text(encoding="utf-8")
                    )
        run_store = PostgresBrowserRunStore(scoped_dsn)
        plan_store = PostgresBrowserPlanStore(scoped_dsn)
        barrier = Barrier(2)
        steps = (
            BrowserStep("navigate", "https://docs.example.com/guide"),
            BrowserStep("read_page"),
        )

        def create() -> tuple[str, bool]:
            barrier.wait(timeout=5)
            run, _plan, replayed = run_store.create_run_with_plan(
                "tenant-a",
                "user-a",
                "web-research",
                "1.0.0",
                plan_store=plan_store,
                steps=steps,
                expected_manifest_digest="a" * 64,
                idempotency_key="browser-run-race",
                request_digest="b" * 64,
            )
            return run.run_id, replayed

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _index: create(), range(2)))

        assert results[0][0] == results[1][0]
        assert sorted(result[1] for result in results) == [False, True]
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('agentproof.tenant_id', %s, true)",
                    ("tenant-a",),
                )
                for table in (
                    "agentproof_browser_runs",
                    "agentproof_browser_plans",
                    "agentproof_browser_outbox",
                    "agentproof_browser_idempotency_keys",
                ):
                    cursor.execute(f"SELECT COUNT(*) FROM {table}")
                    assert cursor.fetchone()[0] == 1
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
