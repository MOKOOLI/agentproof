from __future__ import annotations

import io
import sqlite3
import zipfile
from dataclasses import dataclass

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentproof.browser_api import create_browser_router
from agentproof.api_rate_limits import SQLiteBrowserRateLimiter
from agentproof.browser_runs import BrowserRunStatus, SQLiteBrowserRunStore
from agentproof.manifest import AgentManifest
from agentproof.marketplace_api import MarketplaceIdentity
from agentproof.registry import SQLiteAgentRegistry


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
def browser_api(tmp_path):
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
    run_store = SQLiteBrowserRunStore(tmp_path / "runs.sqlite")
    identity = MarketplaceIdentity(
        user_id="user-a",
        publisher_id="publisher-one",
        tenant_id="tenant-a",
        roles=("publisher",),
    )
    app = FastAPI()
    app.include_router(create_browser_router(run_store, registry, lambda request: identity))
    return TestClient(app), run_store, registry, published


def test_create_run_requires_exact_tenant_consent_and_derives_identity(browser_api) -> None:
    client, run_store, _, _ = browser_api
    response = client.post(
        "/v1/browser/runs",
        json={
            "agent_slug": "web-research",
            "agent_version": "1.0.0",
            "max_actions": 12,
            "max_duration_seconds": 300,
            "max_page_chars": 4000,
        },
    )
    assert response.status_code == 201
    run = response.json()
    assert run["tenant_id"] == "tenant-a"
    assert run["created_by"] == "user-a"
    assert run["status"] == BrowserRunStatus.QUEUED.value
    assert run["max_actions"] == 12
    assert run_store.get_run("tenant-a", run["run_id"]) is not None

    spoofed = client.post(
        "/v1/browser/runs",
        json={
            "agent_slug": "web-research",
            "agent_version": "1.0.0",
            "tenant_id": "tenant-attacker",
        },
    )
    assert spoofed.status_code == 422



def test_idempotency_replays_conflicts_and_is_user_scoped(browser_api) -> None:
    client, run_store, registry, _published = browser_api
    headers = {"Idempotency-Key": "client-request-001"}
    body = {"agent_slug": "web-research", "agent_version": "1.0.0", "max_actions": 12}

    first = client.post("/v1/browser/runs", json=body, headers=headers)
    replay = client.post("/v1/browser/runs", json=body, headers=headers)
    assert first.status_code == 201
    assert replay.status_code == 200
    assert replay.json()["run_id"] == first.json()["run_id"]

    conflict = client.post(
        "/v1/browser/runs",
        json={**body, "max_actions": 13},
        headers=headers,
    )
    assert conflict.status_code == 409

    other_app = FastAPI()
    other_app.include_router(
        create_browser_router(
            run_store,
            registry,
            lambda _request: MarketplaceIdentity(
                user_id="user-b", tenant_id="tenant-a", roles=("member",)
            ),
        )
    )
    other = TestClient(other_app).post("/v1/browser/runs", json=body, headers=headers)
    assert other.status_code == 201
    assert other.json()["run_id"] != first.json()["run_id"]

    registry.grant_installation_consent(
        "tenant-b",
        "web-research",
        "1.0.0",
        authenticated_user_id="user-a",
        expected_manifest_digest=_published.manifest_digest,
    )
    tenant_app = FastAPI()
    tenant_app.include_router(
        create_browser_router(
            run_store,
            registry,
            lambda _request: MarketplaceIdentity(
                user_id="user-a", tenant_id="tenant-b", roles=("member",)
            ),
        )
    )
    other_tenant = TestClient(tenant_app).post(
        "/v1/browser/runs", json=body, headers=headers
    )
    assert other_tenant.status_code == 201
    assert other_tenant.json()["run_id"] not in {
        first.json()["run_id"], other.json()["run_id"]
    }

    with sqlite3.connect(run_store.database) as connection:
        run_count = connection.execute(
            "SELECT COUNT(*) FROM agentproof_browser_runs"
        ).fetchone()[0]
        ledger_count = connection.execute(
            "SELECT COUNT(*) FROM agentproof_browser_idempotency"
        ).fetchone()[0]
        event_count = connection.execute(
            "SELECT COUNT(*) FROM agentproof_browser_run_events"
        ).fetchone()[0]
    assert (run_count, ledger_count, event_count) == (3, 3, 3)






def test_browser_api_rejects_run_creation_when_execution_kill_switch_is_off(
    browser_api,
) -> None:
    _client, run_store, registry, _published = browser_api
    identity = MarketplaceIdentity(
        user_id="user-a",
        publisher_id="publisher-one",
        tenant_id="tenant-a",
        roles=("publisher",),
    )
    app = FastAPI()
    app.include_router(
        create_browser_router(
            run_store,
            registry,
            lambda _request: identity,
            execution_enabled=lambda: False,
        )
    )
    response = TestClient(app).post(
        "/v1/browser/runs",
        json={"agent_slug": "web-research", "agent_version": "1.0.0"},
    )
    assert response.status_code == 503
    assert "kill switch" in response.json()["detail"]
    assert run_store.list_runs("tenant-a") == ()


def test_browser_api_rate_limit_returns_429_and_retry_after(browser_api) -> None:
    _client, run_store, registry, _published = browser_api
    limiter = SQLiteBrowserRateLimiter(
        run_store.database,
        limits={"browser.run.create": (1, 60)},
    )
    identity = MarketplaceIdentity(
        user_id="user-a",
        publisher_id="publisher-one",
        tenant_id="tenant-a",
        roles=("publisher",),
    )
    app = FastAPI()
    app.include_router(
        create_browser_router(
            run_store,
            registry,
            lambda _request: identity,
            rate_limiter=limiter,
        )
    )
    client = TestClient(app)
    body = {"agent_slug": "web-research", "agent_version": "1.0.0"}

    first = client.post("/v1/browser/runs", json=body)
    limited = client.post("/v1/browser/runs", json=body)
    assert first.status_code == 201
    assert limited.status_code == 429
    assert 1 <= int(limited.headers["Retry-After"]) <= 60


def test_invalid_manifest_and_missing_consent_do_not_consume_idempotency_key(
    tmp_path,
) -> None:
    registry = SQLiteAgentRegistry(tmp_path / "marketplace.sqlite")
    manifest = make_manifest()
    published = registry.publish(
        manifest,
        make_package(manifest),
        authenticated_publisher_id="publisher-one",
    )
    run_store = SQLiteBrowserRunStore(tmp_path / "runs.sqlite")
    identity = MarketplaceIdentity(
        user_id="user-a",
        publisher_id="publisher-one",
        tenant_id="tenant-a",
        roles=("member",),
    )
    app = FastAPI()
    app.include_router(create_browser_router(run_store, registry, lambda _request: identity))
    client = TestClient(app)
    headers = {"Idempotency-Key": "consent-retry-001"}
    body = {"agent_slug": "web-research", "agent_version": "1.0.0"}

    missing_manifest = client.post(
        "/v1/browser/runs",
        json={**body, "agent_version": "9.9.9"},
        headers=headers,
    )
    assert missing_manifest.status_code == 404

    missing_consent = client.post("/v1/browser/runs", json=body, headers=headers)
    assert missing_consent.status_code == 403

    registry.grant_installation_consent(
        "tenant-a",
        manifest.slug,
        manifest.version,
        authenticated_user_id="user-a",
        expected_manifest_digest=published.manifest_digest,
    )
    created = client.post("/v1/browser/runs", json=body, headers=headers)
    replay = client.post("/v1/browser/runs", json=body, headers=headers)
    assert created.status_code == 201
    assert replay.status_code == 200
    assert replay.json()["run_id"] == created.json()["run_id"]

    with sqlite3.connect(run_store.database) as connection:
        ledger_count = connection.execute(
            "SELECT COUNT(*) FROM agentproof_browser_idempotency"
        ).fetchone()[0]
    assert ledger_count == 1


def test_sqlite_idempotency_ledger_failure_rolls_back_run_and_event(browser_api) -> None:
    _client, run_store, _registry, _published = browser_api
    with sqlite3.connect(run_store.database) as connection:
        connection.execute(
            """CREATE TRIGGER fail_browser_idempotency_insert
            BEFORE INSERT ON agentproof_browser_idempotency
            BEGIN SELECT RAISE(ABORT, 'forced idempotency ledger failure'); END"""
        )

    with pytest.raises(sqlite3.IntegrityError, match="forced idempotency ledger failure"):
        run_store.create_run_idempotent(
            "tenant-a",
            "user-a",
            "web-research",
            "1.0.0",
            key_digest="a" * 64,
            request_digest="b" * 64,
        )

    with sqlite3.connect(run_store.database) as connection:
        run_count = connection.execute(
            "SELECT COUNT(*) FROM agentproof_browser_runs"
        ).fetchone()[0]
        event_count = connection.execute(
            "SELECT COUNT(*) FROM agentproof_browser_run_events"
        ).fetchone()[0]
        ledger_count = connection.execute(
            "SELECT COUNT(*) FROM agentproof_browser_idempotency"
        ).fetchone()[0]
    assert (run_count, event_count, ledger_count) == (0, 0, 0)


def test_idempotency_key_rejects_unsafe_header(browser_api) -> None:
    client, _run_store, _registry, _published = browser_api
    response = client.post(
        "/v1/browser/runs",
        json={"agent_slug": "web-research", "agent_version": "1.0.0"},
        headers={"Idempotency-Key": "invalid key with spaces"},
    )
    assert response.status_code == 400


def test_run_creation_is_blocked_without_installation_consent(tmp_path) -> None:
    registry = SQLiteAgentRegistry(tmp_path / "marketplace.sqlite")
    manifest = make_manifest()
    registry.publish(
        manifest,
        make_package(manifest),
        authenticated_publisher_id="publisher-one",
    )
    run_store = SQLiteBrowserRunStore(tmp_path / "runs.sqlite")
    app = FastAPI()
    app.include_router(
        create_browser_router(
            run_store,
            registry,
            lambda request: MarketplaceIdentity(user_id="user-a", tenant_id="tenant-b"),
        )
    )

    response = TestClient(app).post(
        "/v1/browser/runs",
        json={"agent_slug": "web-research", "agent_version": "1.0.0"},
    )
    assert response.status_code == 403
    assert run_store.list_events("tenant-b", "missing-run") == ()


def test_browser_run_reads_and_cancellation_are_tenant_scoped(browser_api) -> None:
    client, run_store, _, _ = browser_api
    created = client.post(
        "/v1/browser/runs",
        json={"agent_slug": "web-research", "agent_version": "1.0.0"},
    ).json()
    run_id = created["run_id"]

    details = client.get(f"/v1/browser/runs/{run_id}")
    assert details.status_code == 200
    assert details.json()["tenant_id"] == "tenant-a"

    events = client.get(f"/v1/browser/runs/{run_id}/events")
    assert events.status_code == 200
    assert events.json()["count"] == 1
    assert events.json()["items"][0]["event_type"] == "run.created"

    cancelled = client.post(f"/v1/browser/runs/{run_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == BrowserRunStatus.CANCELLED.value
    assert run_store.get_run("tenant-a", run_id).cancel_requested is True

    other_app = FastAPI()
    other_app.include_router(
        create_browser_router(
            run_store,
            browser_api[2],
            lambda request: MarketplaceIdentity(user_id="other-user", tenant_id="tenant-other"),
        )
    )
    other_client = TestClient(other_app)
    assert other_client.get(f"/v1/browser/runs/{run_id}").status_code == 404
    assert other_client.get(f"/v1/browser/runs/{run_id}/events").status_code == 404
    assert other_client.post(f"/v1/browser/runs/{run_id}/cancel").status_code == 404


def test_browser_api_rejects_missing_tenant_identity(browser_api) -> None:
    _, run_store, registry, _ = browser_api
    app = FastAPI()
    app.include_router(
        create_browser_router(
            run_store,
            registry,
            lambda request: MarketplaceIdentity(user_id="user-no-tenant"),
        )
    )
    response = TestClient(app).get("/v1/browser/runs/not-a-run")
    assert response.status_code == 403


def test_run_history_is_creator_scoped_with_tenant_admin_pagination(browser_api) -> None:
    client, run_store, registry, _ = browser_api
    own = run_store.create_run("tenant-a", "user-a", "web-research", "1.0.0")
    run_store.create_run("tenant-a", "user-b", "web-research", "1.0.0")

    own_history = client.get("/v1/browser/runs?limit=1")
    assert own_history.status_code == 200
    assert own_history.json()["count"] == 1
    assert own_history.json()["items"][0]["run_id"] == own.run_id
    assert own_history.json()["next_cursor"] is not None

    invalid_cursor = client.get("/v1/browser/runs?before_created_at=2026-01-01T00:00:00Z")
    assert invalid_cursor.status_code == 400

    admin_app = FastAPI()
    admin_app.include_router(
        create_browser_router(
            run_store,
            registry,
            lambda request: MarketplaceIdentity(
                user_id="admin-user",
                tenant_id="tenant-a",
                roles=("tenant_admin",),
            ),
        )
    )
    admin_client = TestClient(admin_app)
    first_page = admin_client.get("/v1/browser/runs?limit=1")
    assert first_page.status_code == 200
    assert first_page.json()["count"] == 1
    cursor = first_page.json()["next_cursor"]
    assert cursor is not None

    second_page = admin_client.get(
        "/v1/browser/runs",
        params={
            "limit": 1,
            "before_created_at": cursor["before_created_at"],
            "before_run_id": cursor["before_run_id"],
        },
    )
    assert second_page.status_code == 200
    assert second_page.json()["count"] == 1
    assert second_page.json()["items"][0]["created_by"] != first_page.json()["items"][0]["created_by"]



def test_browser_approval_api_requires_tenant_admin_and_persists_decision(browser_api):
    client, run_store, registry, _ = browser_api
    created = client.post(
        "/v1/browser/runs",
        json={"agent_slug": "web-research", "agent_version": "1.0.0"},
    ).json()
    run_id = created["run_id"]
    run_store.transition("tenant-a", run_id, BrowserRunStatus.RUNNING)
    run_store.pause_for_approval(
        "tenant-a", run_id,
        {
            "index": 0,
            "action": "browser.navigate",
            "resource": "docs.example.com",
            "plan_digest": "a" * 64,
            "manifest_digest": "b" * 64,
            "policy_revision": "c" * 64,
        },
    )

    requested = client.post(
        f"/v1/browser/runs/{run_id}/approvals",
        json={
            "step_index": 0,
            "action": "browser.navigate",
            "resource": "docs.example.com",
        },
    )
    assert requested.status_code == 201
    approval = requested.json()
    assert approval["status"] == "pending"

    denied_app = FastAPI()
    denied_app.include_router(
        create_browser_router(
            run_store, registry,
            lambda request: MarketplaceIdentity(
                user_id="reviewer", tenant_id="tenant-a", roles=("viewer",)
            ),
        )
    )
    denied = TestClient(denied_app).post(
        f"/v1/browser/approvals/{approval['approval_id']}/decision",
        json={"decision": "approved", "request_digest": approval["request_digest"]},
    )
    assert denied.status_code == 403

    admin_app = FastAPI()
    admin_app.include_router(
        create_browser_router(
            run_store, registry,
            lambda request: MarketplaceIdentity(
                user_id="reviewer", tenant_id="tenant-a", roles=("tenant_admin",)
            ),
        )
    )
    admin = TestClient(admin_app)
    decision = admin.post(
        f"/v1/browser/approvals/{approval['approval_id']}/decision",
        json={
            "decision": "approved",
            "request_digest": approval["request_digest"],
            "reason": "Reviewed against requested scope",
        },
    )
    assert decision.status_code == 200
    assert decision.json()["status"] == "approved"
    assert decision.json()["decided_by"] == "reviewer"

    listed = admin.get(f"/v1/browser/runs/{run_id}/approvals")
    assert listed.status_code == 200
    assert listed.json()["items"][0]["status"] == "approved"
    # Approval evidence does not silently resume or execute the paused run.
    assert run_store.get_run("tenant-a", run_id).status is BrowserRunStatus.AWAITING_APPROVAL


def test_resume_endpoint_requires_tenant_admin_and_queues_exact_approved_digest(browser_api):
    client, run_store, registry, _ = browser_api
    created = client.post(
        "/v1/browser/runs",
        json={"agent_slug": "web-research", "agent_version": "1.0.0"},
    ).json()
    run_id = created["run_id"]
    run_store.transition("tenant-a", run_id, BrowserRunStatus.RUNNING)
    run_store.pause_for_approval(
        "tenant-a", run_id,
        {
            "index": 0,
            "action": "browser.navigate",
            "resource": "docs.example.com",
            "plan_digest": "a" * 64,
            "manifest_digest": "b" * 64,
            "policy_revision": "c" * 64,
        },
    )
    requested = client.post(
        f"/v1/browser/runs/{run_id}/approvals",
        json={
            "step_index": 0,
            "action": "browser.navigate",
            "resource": "docs.example.com",
        },
    ).json()

    class ResumeStore:
        def __init__(self):
            self.calls = []

        def consume_approved(self, tenant_id, approval_id, resumed_by, *, expected_request_digest):
            self.calls.append((tenant_id, approval_id, resumed_by, expected_request_digest))
            @dataclass
            class Attempt:
                tenant_id: str
                attempt_id: str
                approval_id: str
                run_id: str
                status: str

            return Attempt(
                tenant_id=tenant_id,
                attempt_id="attempt-1",
                approval_id=approval_id,
                run_id=run_id,
                status="queued",
            )

    resume_store = ResumeStore()
    admin_app = FastAPI()
    admin_app.include_router(
        create_browser_router(
            run_store,
            registry,
            lambda request: MarketplaceIdentity(
                user_id="reviewer", tenant_id="tenant-a", roles=("tenant_admin",)
            ),
            resume_store=resume_store,
        )
    )
    admin = TestClient(admin_app)
    response = admin.post(
        f"/v1/browser/approvals/{requested['approval_id']}/resume",
        json={"request_digest": requested["request_digest"]},
    )
    assert response.status_code == 202
    assert response.json()["attempt_id"] == "attempt-1"
    assert resume_store.calls == [
        ("tenant-a", requested["approval_id"], "reviewer", requested["request_digest"])
    ]

    denied_app = FastAPI()
    denied_app.include_router(
        create_browser_router(
            run_store,
            registry,
            lambda request: MarketplaceIdentity(
                user_id="viewer", tenant_id="tenant-a", roles=("viewer",)
            ),
            resume_store=resume_store,
        )
    )
    denied = TestClient(denied_app).post(
        f"/v1/browser/approvals/{requested['approval_id']}/resume",
        json={"request_digest": requested["request_digest"]},
    )
    assert denied.status_code == 403
    assert len(resume_store.calls) == 1


def test_live_event_stream_replays_terminal_run_events(browser_api) -> None:
    client, run_store, _, _ = browser_api
    created = client.post(
        "/v1/browser/runs",
        json={"agent_slug": "web-research", "agent_version": "1.0.0"},
    ).json()
    run_id = created["run_id"]
    run_store.transition("tenant-a", run_id, BrowserRunStatus.RUNNING)
    run_store.transition("tenant-a", run_id, BrowserRunStatus.SUCCEEDED)

    response = client.get(
        f"/v1/browser/runs/{run_id}/events/stream",
        headers={"Last-Event-ID": "0"},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "event: run.created" in response.text
    assert "event: run.status_changed" in response.text
    assert '"to":"succeeded"' in response.text
    assert "id: 3" in response.text


def test_live_event_stream_is_tenant_scoped(browser_api) -> None:
    _, run_store, registry, _ = browser_api
    created = run_store.create_run(
        "tenant-a", "user-a", "web-research", "1.0.0"
    )
    other_app = FastAPI()
    other_app.include_router(
        create_browser_router(
            run_store,
            registry,
            lambda request: MarketplaceIdentity(
                user_id="other-user", tenant_id="tenant-other"
            ),
        )
    )
    response = TestClient(other_app).get(
        f"/v1/browser/runs/{created.run_id}/events/stream"
    )
    assert response.status_code == 404


def test_live_event_stream_rejects_invalid_replay_cursor(browser_api) -> None:
    client, _, _, _ = browser_api
    response = client.get(
        "/v1/browser/runs/unknown/events/stream",
        headers={"Last-Event-ID": "not-an-integer"},
    )
    assert response.status_code == 400


def test_live_event_stream_resumes_after_last_event_id(browser_api) -> None:
    client, run_store, _, _ = browser_api
    created = client.post(
        "/v1/browser/runs",
        json={"agent_slug": "web-research", "agent_version": "1.0.0"},
    ).json()
    run_id = created["run_id"]
    run_store.transition("tenant-a", run_id, BrowserRunStatus.RUNNING)
    run_store.transition("tenant-a", run_id, BrowserRunStatus.SUCCEEDED)

    response = client.get(
        f"/v1/browser/runs/{run_id}/events/stream?after_sequence=1",
        headers={"Last-Event-ID": "2"},
    )
    assert response.status_code == 200
    assert "event: run.created" not in response.text
    assert "id: 2" not in response.text
    assert "id: 3" in response.text
    assert '"to":"succeeded"' in response.text


def test_same_tenant_users_cannot_read_or_cancel_each_others_runs(browser_api) -> None:
    client, run_store, registry, _ = browser_api
    other_run = run_store.create_run(
        "tenant-a", "user-b", "web-research", "1.0.0"
    )

    assert client.get(f"/v1/browser/runs/{other_run.run_id}").status_code == 404
    assert client.get(
        f"/v1/browser/runs/{other_run.run_id}/events"
    ).status_code == 404
    assert client.get(
        f"/v1/browser/runs/{other_run.run_id}/events/stream"
    ).status_code == 404
    assert client.get(
        f"/v1/browser/runs/{other_run.run_id}/approvals"
    ).status_code == 404
    assert client.get(
        f"/v1/browser/runs/{other_run.run_id}/plan"
    ).status_code == 404
    assert client.post(
        f"/v1/browser/runs/{other_run.run_id}/cancel"
    ).status_code == 404
    assert run_store.get_run("tenant-a", other_run.run_id).status is BrowserRunStatus.QUEUED

    admin_app = FastAPI()
    admin_app.include_router(
        create_browser_router(
            run_store,
            registry,
            lambda _request: MarketplaceIdentity(
                user_id="tenant-admin",
                tenant_id="tenant-a",
                roles=("tenant_admin",),
            ),
        )
    )
    admin = TestClient(admin_app)
    assert admin.get(f"/v1/browser/runs/{other_run.run_id}").status_code == 200
    assert admin.get(
        f"/v1/browser/runs/{other_run.run_id}/events"
    ).status_code == 200
    assert admin.get(
        f"/v1/browser/runs/{other_run.run_id}/approvals"
    ).status_code == 200
    assert admin.post(
        f"/v1/browser/runs/{other_run.run_id}/cancel"
    ).status_code == 200
