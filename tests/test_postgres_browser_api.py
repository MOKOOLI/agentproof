from __future__ import annotations

import io
from concurrent.futures import ThreadPoolExecutor
import os
import zipfile
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from agentproof.browser_api import create_browser_router
from agentproof.api_rate_limits import PostgresBrowserRateLimiter
from agentproof.control_plane import PostgresBrowserExecutionGate
from agentproof.browser_runs import BrowserRunStatus
from agentproof.browser_worker import BrowserStep
from agentproof.manifest import AgentManifest
from agentproof.marketplace_api import MarketplaceIdentity
from agentproof.postgres_browser_approvals import PostgresBrowserApprovalStore
from agentproof.postgres_browser_plans import PostgresBrowserPlanStore
from agentproof.postgres_browser_runs import PostgresBrowserRunStore
from agentproof.registry import SQLiteAgentRegistry

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="PostgreSQL integration DSN not configured")
ROOT = Path(__file__).parents[1]


def make_manifest() -> AgentManifest:
    return AgentManifest.from_dict(
        {
            "schema_version": 1,
            "slug": "web-research",
            "name": "Web Research",
            "version": "1.0.0",
            "description": "Read-only web research agent.",
            "publisher_id": "publisher-one",
            "runtime": "python3.12",
            "entrypoint": "agent.main:run",
            "permissions": {
                "actions": ["browser.read", "browser.navigate"],
                "domains": ["docs.example.com"],
                "data_access": ["public_web"],
            },
        }
    )


def make_package(manifest: AgentManifest) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("agentproof.yaml", manifest.canonical_json())
        archive.writestr("agent.py", "def run(): return {}")
    return output.getvalue()


@pytest.fixture
def postgres_browser_api(tmp_path):
    assert DSN is not None
    schema = f"agentproof_api_plan_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    (ROOT / "migrations/0001_browser_control_plane.sql").read_text(
                        encoding="utf-8"
                    )
                )
                cursor.execute(
                    (ROOT / "migrations/0003_browser_plans.sql").read_text(
                        encoding="utf-8"
                    )
                )
                cursor.execute(
                    (ROOT / "migrations/0014_browser_run_idempotency.sql").read_text(
                        encoding="utf-8"
                    )
                )
                cursor.execute(
                    (ROOT / "migrations/0015_api_rate_limits.sql").read_text(
                        encoding="utf-8"
                    )
                )
                cursor.execute(
                    (ROOT / "migrations/0016_browser_execution_kill_switch.sql").read_text(
                        encoding="utf-8"
                    )
                )
        registry = SQLiteAgentRegistry(tmp_path / "marketplace.sqlite")
        manifest = make_manifest()
        published = registry.publish(
            manifest,
            make_package(manifest),
            authenticated_publisher_id="publisher-one",
        )
        registry.grant_installation_consent(
            "tenant-a",
            manifest.slug,
            manifest.version,
            authenticated_user_id="user-a",
            expected_manifest_digest=published.manifest_digest,
        )
        run_store = PostgresBrowserRunStore(scoped_dsn)
        plan_store = PostgresBrowserPlanStore(scoped_dsn)
        approvals = PostgresBrowserApprovalStore(run_store)
        app = FastAPI()
        app.include_router(
            create_browser_router(
                run_store,
                registry,
                lambda _request: MarketplaceIdentity(
                    user_id="user-a",
                    tenant_id="tenant-a",
                    roles=("member",),
                ),
                approval_store=approvals,
                plan_store=plan_store,
            )
        )
        yield TestClient(app), run_store, plan_store, registry, published
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_run_and_plan_are_created_atomically_before_queue_outbox(
    postgres_browser_api,
) -> None:
    client, run_store, plan_store, _registry, published = postgres_browser_api
    response = client.post(
        "/v1/browser/runs",
        json={
            "agent_slug": "web-research",
            "agent_version": "1.0.0",
            "steps": [
                {"action": "navigate", "url": "https://docs.example.com/guide"},
                {"action": "read_page"},
            ],
            "max_actions": 20,
        },
    )
    assert response.status_code == 201
    payload = response.json()
    assert payload["status"] == BrowserRunStatus.QUEUED.value
    assert payload["tenant_id"] == "tenant-a"
    assert payload["created_by"] == "user-a"
    assert payload["plan"]["manifest_digest"] == published.manifest_digest
    assert payload["plan"]["step_count"] == 2

    plan = plan_store.load_plan("tenant-a", payload["run_id"])
    assert plan.manifest_digest == published.manifest_digest
    plan_response = client.get(f"/v1/browser/runs/{payload['run_id']}/plan")
    assert plan_response.status_code == 200
    assert plan_response.json()["plan_digest"] == plan.plan_digest
    assert plan_response.json()["steps"] == [
        {"action": "navigate", "url": "https://docs.example.com/guide"},
        {"action": "read_page"},
    ]
    assert plan.steps == (
        BrowserStep("navigate", "https://docs.example.com/guide"),
        BrowserStep("read_page"),
    )

    with psycopg.connect(run_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('agentproof.tenant_id', %s, true)",
                ("tenant-a",),
            )
            cursor.execute(
                "SELECT event_type FROM agentproof_browser_run_events "
                "WHERE tenant_id=%s AND run_id=%s ORDER BY sequence",
                ("tenant-a", payload["run_id"]),
            )
            events = [row[0] for row in cursor.fetchall()]
            cursor.execute(
                "SELECT COUNT(*) FROM agentproof_browser_outbox "
                "WHERE tenant_id=%s AND run_id=%s",
                ("tenant-a", payload["run_id"]),
            )
            outbox_count = cursor.fetchone()[0]
    assert events == ["run.created", "run.plan_saved"]
    assert outbox_count == 1



def test_postgres_idempotency_replay_conflict_and_parallel_requests(
    postgres_browser_api,
) -> None:
    client, run_store, _plan_store, _registry, published = postgres_browser_api
    body = {
        "agent_slug": "web-research",
        "agent_version": "1.0.0",
        "steps": [
            {"action": "navigate", "url": "https://docs.example.com/guide"},
            {"action": "read_page"},
        ],
    }
    headers = {"Idempotency-Key": "pg-parallel-request-001"}

    def submit():
        return client.post("/v1/browser/runs", json=body, headers=headers)

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(lambda _index: submit(), range(6)))

    assert sum(response.status_code == 201 for response in responses) == 1
    assert sum(response.status_code == 200 for response in responses) == 5
    run_ids = {response.json()["run_id"] for response in responses}
    assert len(run_ids) == 1
    run_id = next(iter(run_ids))
    assert all(
        response.json()["plan"]["manifest_digest"] == published.manifest_digest
        for response in responses
    )

    changed = {
        **body,
        "steps": [
            {"action": "navigate", "url": "https://docs.example.com/other"},
            {"action": "read_page"},
        ],
    }
    conflict = client.post("/v1/browser/runs", json=changed, headers=headers)
    assert conflict.status_code == 409

    with psycopg.connect(run_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('agentproof.tenant_id', %s, true)",
                ("tenant-a",),
            )
            cursor.execute(
                "SELECT COUNT(*) FROM agentproof_browser_runs WHERE tenant_id=%s",
                ("tenant-a",),
            )
            run_count = cursor.fetchone()[0]
            cursor.execute(
                "SELECT COUNT(*) FROM agentproof_browser_idempotency WHERE tenant_id=%s",
                ("tenant-a",),
            )
            ledger_count = cursor.fetchone()[0]
            cursor.execute(
                "SELECT COUNT(*) FROM agentproof_browser_run_events WHERE tenant_id=%s AND run_id=%s",
                ("tenant-a", run_id),
            )
            event_count = cursor.fetchone()[0]
            cursor.execute(
                "SELECT COUNT(*) FROM agentproof_browser_plans WHERE tenant_id=%s AND run_id=%s",
                ("tenant-a", run_id),
            )
            plan_count = cursor.fetchone()[0]
            cursor.execute(
                "SELECT COUNT(*) FROM agentproof_browser_outbox WHERE tenant_id=%s AND run_id=%s",
                ("tenant-a", run_id),
            )
            outbox_count = cursor.fetchone()[0]
    assert (run_count, ledger_count, event_count, plan_count, outbox_count) == (1, 1, 2, 1, 1)






def test_postgres_execution_kill_switch_is_audited_and_fails_closed(
    postgres_browser_api,
) -> None:
    _client, run_store, _plan_store, _registry, _published = postgres_browser_api
    gate = PostgresBrowserExecutionGate(run_store.dsn)
    assert gate.is_enabled() is False

    assert gate.set_enabled(
        True, actor_id="ops-operator", reason="Isolation verification completed"
    ) is True
    assert gate.is_enabled() is True
    assert gate.set_enabled(
        False, actor_id="ops-operator", reason="Emergency stop drill"
    ) is False
    assert gate.is_enabled() is False

    with psycopg.connect(run_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT previous_enabled, enabled, actor_id, reason "
                "FROM agentproof_control_plane_flag_events ORDER BY changed_at, event_id"
            )
            events = cursor.fetchall()
    assert events == [
        (False, True, "ops-operator", "Isolation verification completed"),
        (True, False, "ops-operator", "Emergency stop drill"),
    ]

    with psycopg.connect(run_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM agentproof_control_plane_flags "
                "WHERE flag_key='browser_execution_enabled'"
            )
    assert gate.is_enabled() is False
    with pytest.raises(RuntimeError, match="flag is missing"):
        gate.set_enabled(True, actor_id="ops-operator", reason="Must fail closed")



def test_postgres_rate_limiter_is_tenant_user_scoped_and_fixed_window(
    postgres_browser_api,
) -> None:
    _client, run_store, _plan_store, _registry, _published = postgres_browser_api
    limiter = PostgresBrowserRateLimiter(
        run_store.dsn,
        limits={"browser.run.create": (2, 60)},
    )
    with ThreadPoolExecutor(max_workers=6) as pool:
        concurrent = list(
            pool.map(
                lambda _index: limiter.check(
                    "tenant-a", "user-a", "browser.run.create"
                ),
                range(6),
            )
        )
    other_user = limiter.check("tenant-a", "user-b", "browser.run.create")
    other_tenant = limiter.check("tenant-b", "user-a", "browser.run.create")

    assert sum(item.allowed for item in concurrent) == 2
    blocked = [item for item in concurrent if not item.allowed]
    assert len(blocked) == 4
    assert all(1 <= item.retry_after_seconds <= 60 for item in blocked)
    assert other_user.allowed
    assert other_tenant.allowed


def test_invalid_plan_does_not_consume_postgres_idempotency_key(
    postgres_browser_api,
) -> None:
    client, _run_store, _plan_store, _registry, _published = postgres_browser_api
    headers = {"Idempotency-Key": "invalid-plan-retry-001"}
    invalid = {
        "agent_slug": "web-research",
        "agent_version": "1.0.0",
        "steps": [
            {"action": "navigate", "url": "http://docs.example.com/guide"},
            {"action": "read_page"},
        ],
    }
    rejected = client.post("/v1/browser/runs", json=invalid, headers=headers)
    assert rejected.status_code == 422

    valid = {
        **invalid,
        "steps": [
            {"action": "navigate", "url": "https://docs.example.com/guide"},
            {"action": "read_page"},
        ],
    }
    created = client.post("/v1/browser/runs", json=valid, headers=headers)
    replay = client.post("/v1/browser/runs", json=valid, headers=headers)
    assert created.status_code == 201
    assert replay.status_code == 200
    assert replay.json()["run_id"] == created.json()["run_id"]


def test_postgres_idempotency_ledger_failure_rolls_back_run_plan_events_and_outbox(
    postgres_browser_api,
) -> None:
    _client, run_store, _plan_store, _registry, published = postgres_browser_api
    with psycopg.connect(run_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """CREATE FUNCTION agentproof_fail_idempotency_insert()
                RETURNS trigger LANGUAGE plpgsql AS
                'BEGIN RAISE EXCEPTION ''forced idempotency ledger failure''; END;'"""
            )
            cursor.execute(
                """CREATE TRIGGER fail_browser_idempotency_insert
                BEFORE INSERT ON agentproof_browser_idempotency
                FOR EACH ROW EXECUTE FUNCTION agentproof_fail_idempotency_insert()"""
            )

    try:
        with pytest.raises(psycopg.Error, match="forced idempotency ledger failure"):
            run_store.create_run_with_plan_idempotent(
                "tenant-a",
                "user-a",
                "web-research",
                "1.0.0",
                plan_store=_plan_store,
                steps=(
                    BrowserStep("navigate", "https://docs.example.com/guide"),
                    BrowserStep("read_page"),
                ),
                expected_manifest_digest=published.manifest_digest,
                key_digest="a" * 64,
                request_digest="b" * 64,
            )
    finally:
        with psycopg.connect(run_store.dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "DROP TRIGGER IF EXISTS fail_browser_idempotency_insert "
                    "ON agentproof_browser_idempotency"
                )
                cursor.execute("DROP FUNCTION IF EXISTS agentproof_fail_idempotency_insert()")

    with psycopg.connect(run_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('agentproof.tenant_id', %s, true)",
                ("tenant-a",),
            )
            counts = []
            for table in (
                "agentproof_browser_runs",
                "agentproof_browser_run_events",
                "agentproof_browser_plans",
                "agentproof_browser_outbox",
                "agentproof_browser_idempotency",
            ):
                cursor.execute(f"SELECT COUNT(*) FROM {table} WHERE tenant_id=%s", ("tenant-a",))
                counts.append(cursor.fetchone()[0])
    assert counts == [0, 0, 0, 0, 0]


def test_invalid_plan_rolls_back_run_and_outbox(postgres_browser_api) -> None:
    client, run_store, _plan_store, _registry, _published = postgres_browser_api
    missing_steps = client.post(
        "/v1/browser/runs",
        json={"agent_slug": "web-research", "agent_version": "1.0.0"},
    )
    assert missing_steps.status_code == 422

    invalid_steps = client.post(
        "/v1/browser/runs",
        json={
            "agent_slug": "web-research",
            "agent_version": "1.0.0",
            "steps": [
                {"action": "read_page"},
                {"action": "navigate", "url": "https://docs.example.com"},
            ],
        },
    )
    assert invalid_steps.status_code == 422
    with psycopg.connect(run_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('agentproof.tenant_id', %s, true)",
                ("tenant-a",),
            )
            cursor.execute("SELECT COUNT(*) FROM agentproof_browser_runs")
            run_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM agentproof_browser_outbox")
            outbox_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM agentproof_browser_plans")
            plan_count = cursor.fetchone()[0]
    assert run_count == 0
    assert outbox_count == 0
    assert plan_count == 0


def test_plan_creation_rejects_hosts_outside_manifest_permissions(
    postgres_browser_api,
) -> None:
    client, run_store, _plan_store, _registry, _published = postgres_browser_api
    response = client.post(
        "/v1/browser/runs",
        json={
            "agent_slug": "web-research",
            "agent_version": "1.0.0",
            "steps": [
                {"action": "navigate", "url": "https://attacker.example/"},
                {"action": "read_page"},
            ],
        },
    )
    assert response.status_code == 403
    with psycopg.connect(run_store.dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('agentproof.tenant_id', %s, true)",
                ("tenant-a",),
            )
            cursor.execute("SELECT COUNT(*) FROM agentproof_browser_runs")
            assert cursor.fetchone()[0] == 0
