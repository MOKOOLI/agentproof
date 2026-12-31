from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import os
from pathlib import Path
from uuid import uuid4

import psycopg

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from psycopg.conninfo import make_conninfo

from agentproof.api_rate_limits import PostgresBrowserRateLimiter, SQLiteBrowserRateLimiter
from agentproof.marketplace_api import MarketplaceIdentity
from agentproof.worker_control import PostgresWorkerControlStore
from agentproof.worker_control_api import create_worker_control_router


@dataclass(frozen=True)
class State:
    enabled: bool = True
    epoch: int = 1
    reason: str | None = None
    updated_by: str = "system"
    updated_at: datetime = datetime(2026, 12, 31, tzinfo=UTC)


@dataclass(frozen=True)
class Decision:
    allowed: bool = True
    retry_after_seconds: int = 17


class FakeStore:
    def __init__(self) -> None:
        self.state = State()
        self.calls: list[tuple[bool, str, str]] = []
        self.fail = False

    def read_state(self) -> State:
        if self.fail:
            raise RuntimeError("database unavailable")
        return self.state

    def set_enabled(self, enabled: bool, *, actor_id: str, reason: str) -> State:
        if self.fail:
            raise RuntimeError("database unavailable")
        self.calls.append((enabled, actor_id, reason))
        self.state = State(enabled, self.state.epoch + 1, reason, actor_id)
        return self.state


def make_limiter(decision: Decision | None = None, fail: bool = False) -> PostgresBrowserRateLimiter:
    limiter = PostgresBrowserRateLimiter(
        "postgresql://unused/agentproof",
        limits={"worker.control": (10, 60)},
    )
    selected = decision or Decision()
    calls: list[tuple[str, str, str]] = []

    def check(tenant_id: str, user_id: str, bucket: str) -> Decision:
        calls.append((tenant_id, user_id, bucket))
        if fail:
            raise RuntimeError("limiter unavailable")
        return selected

    limiter.__dict__["check"] = check
    limiter.__dict__["calls"] = calls
    return limiter


def make_client(identity: MarketplaceIdentity | None, store: FakeStore | None = None,
                limiter: PostgresBrowserRateLimiter | None = None) -> tuple[TestClient, FakeStore, PostgresBrowserRateLimiter]:
    actual_store = store or FakeStore()
    actual_limiter = limiter or make_limiter()
    app = FastAPI()
    app.include_router(
        create_worker_control_router(
            actual_store,
            lambda _request: identity,
            actual_limiter,
            platform_tenant_id="platform-system",
        )
    )
    return TestClient(app), actual_store, actual_limiter


def test_platform_admin_can_read_and_pause_with_audited_actor() -> None:
    identity = MarketplaceIdentity(
        user_id="admin-7", tenant_id="platform-system", roles=("platform_admin",)
    )
    client, store, limiter = make_client(identity)

    read = client.get("/v1/platform/worker-control")
    assert read.status_code == 200
    assert read.json()["enabled"] is True
    assert read.headers["cache-control"] == "no-store"

    paused = client.post(
        "/v1/platform/worker-control",
        json={"enabled": False, "reason": "incident response"},
    )
    assert paused.status_code == 200
    assert paused.json()["enabled"] is False
    assert paused.json()["updated_by"] == "admin-7"
    assert store.calls == [(False, "admin-7", "incident response")]
    assert limiter.__dict__["calls"] == [
        ("platform-system", "admin-7", "worker.control"),
        ("platform-system", "admin-7", "worker.control"),
    ]


def test_missing_identity_and_non_admin_are_rejected() -> None:
    client, _, _ = make_client(None)
    assert client.get("/v1/platform/worker-control").status_code == 401

    identity = MarketplaceIdentity(
        user_id="user-1", tenant_id="tenant-a", roles=("publisher",)
    )
    client, _, limiter = make_client(identity)
    assert client.get("/v1/platform/worker-control").status_code == 403
    assert limiter.__dict__["calls"] == []



def test_platform_admin_role_from_an_ordinary_tenant_is_rejected() -> None:
    identity = MarketplaceIdentity(
        user_id="tenant-admin",
        tenant_id="tenant-a",
        roles=("platform_admin",),
    )
    client, _, limiter = make_client(identity)
    response = client.post(
        "/v1/platform/worker-control",
        json={"enabled": False, "reason": "tenant-level admin is not global admin"},
    )
    assert response.status_code == 403
    assert limiter.__dict__["calls"] == []


def test_rate_limit_and_limiter_outage_fail_closed() -> None:
    identity = MarketplaceIdentity(
        user_id="admin-1", tenant_id="platform-system", roles=("platform_admin",)
    )
    client, _, _ = make_client(identity, limiter=make_limiter(Decision(False, 23)))
    limited = client.get("/v1/platform/worker-control")
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "23"

    client, _, _ = make_client(identity, limiter=make_limiter(fail=True))
    assert client.get("/v1/platform/worker-control").status_code == 503


@pytest.mark.parametrize(
    "body",
    [
        {"enabled": 1, "reason": "bad type"},
        {"enabled": False, "reason": ""},
        {"enabled": False, "reason": "ok", "actor_id": "forged"},
    ],
)
def test_control_body_is_strict(body: dict[str, object]) -> None:
    identity = MarketplaceIdentity(
        user_id="admin-1", tenant_id="platform-system", roles=("platform_admin",)
    )
    client, store, _ = make_client(identity)
    response = client.post("/v1/platform/worker-control", json=body)
    assert response.status_code == 422
    assert store.calls == []


def test_database_outage_fails_closed() -> None:
    identity = MarketplaceIdentity(
        user_id="admin-1", tenant_id="platform-system", roles=("platform_admin",)
    )
    store = FakeStore()
    store.fail = True
    client, _, _ = make_client(identity, store=store)
    assert client.get("/v1/platform/worker-control").status_code == 503
    assert client.post(
        "/v1/platform/worker-control",
        json={"enabled": False, "reason": "incident"},
    ).status_code == 503


def test_router_requires_explicit_worker_control_rate_bucket() -> None:
    missing_bucket = make_limiter()
    missing_bucket.limits = {"browser.run.create": (1, 60)}

    store = FakeStore()
    with pytest.raises(ValueError, match="worker.control"):
        create_worker_control_router(
            store,
            lambda _request: MarketplaceIdentity(
                user_id="admin-1", tenant_id="tenant-a", roles=("platform_admin",)
            ),
            missing_bucket,
            platform_tenant_id="platform-system",
        )


POSTGRES_DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")


@pytest.mark.skipif(not POSTGRES_DSN, reason="PostgreSQL integration DSN not configured")
def test_management_http_api_mutates_postgres_and_records_authenticated_actor() -> None:
    assert POSTGRES_DSN is not None
    schema = f"agentproof_worker_control_api_{uuid4().hex[:12]}"
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(POSTGRES_DSN, options=f"-csearch_path={schema}")
    migration = (
        Path(__file__).parents[1] / "migrations" / "0016_worker_control_state.sql"
    ).read_text(encoding="utf-8")
    try:
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    (Path(__file__).parents[1] / "migrations" / "0015_api_rate_limits.sql")
                    .read_text(encoding="utf-8")
                )
                cursor.execute(migration)
        store = PostgresWorkerControlStore(scoped_dsn)
        def fixed_clock() -> datetime:
            return datetime(2026, 12, 31, tzinfo=UTC)
        limiter = PostgresBrowserRateLimiter(
            scoped_dsn, limits={"worker.control": (10, 60)}, clock=fixed_clock
        )
        identity = MarketplaceIdentity(
            user_id="oidc-admin-42",
            tenant_id="platform-system",
            roles=("platform_admin",),
        )
        app = FastAPI()
        app.include_router(
            create_worker_control_router(
                store, lambda _request: identity, limiter,
                platform_tenant_id="platform-system",
            )
        )
        client = TestClient(app)

        paused = client.post(
            "/v1/platform/worker-control",
            json={"enabled": False, "reason": "verified incident"},
        )
        assert paused.status_code == 200
        assert paused.json()["enabled"] is False
        assert paused.json()["epoch"] == 2
        assert paused.json()["updated_by"] == "oidc-admin-42"

        current = client.get("/v1/platform/worker-control")
        assert current.status_code == 200
        assert current.json()["enabled"] is False
        assert current.json()["reason"] == "verified incident"

        # Two independent limiter instances share one PostgreSQL counter.
        second_process_limiter = PostgresBrowserRateLimiter(
            scoped_dsn, limits={"worker.control": (10, 60)}, clock=fixed_clock
        )
        for _ in range(4):
            assert limiter.check("platform-system", "oidc-admin-42", "worker.control").allowed
        for _ in range(4):
            assert second_process_limiter.check(
                "platform-system", "oidc-admin-42", "worker.control"
            ).allowed
        assert not limiter.check(
            "platform-system", "oidc-admin-42", "worker.control"
        ).allowed

        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT epoch, enabled, actor_id, reason "
                    "FROM agentproof_worker_control_events ORDER BY epoch"
                )
                assert cursor.fetchall() == [
                    (1, True, "system", "initial state"),
                    (2, False, "oidc-admin-42", "verified incident"),
                ]
    finally:
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_router_rejects_local_sqlite_rate_limiter(tmp_path) -> None:
    identity = MarketplaceIdentity(
        user_id="admin-1", tenant_id="platform-system", roles=("platform_admin",)
    )
    with pytest.raises(ValueError, match="shared PostgresBrowserRateLimiter"):
        create_worker_control_router(
            FakeStore(),
            lambda _request: identity,
            SQLiteBrowserRateLimiter(tmp_path / "local.sqlite"),
            platform_tenant_id="platform-system",
        )


@pytest.mark.parametrize(
    ("body", "content_type", "expected_status"),
    [
        ('{"enabled":false,"enabled":true,"reason":"duplicate"}', "application/json", 400),
        ('{"enabled":false,"reason":NaN}', "application/json", 400),
        ('{"enabled":false,"reason":"x"}', "text/plain", 415),
        ('{"enabled":false,"reason":"' + ("x" * 2_100) + '"}', "application/json", 413),
    ],
)
def test_control_endpoint_rejects_ambiguous_or_oversized_http_bodies(
    body: str, content_type: str, expected_status: int
) -> None:
    identity = MarketplaceIdentity(
        user_id="admin-1", tenant_id="platform-system", roles=("platform_admin",)
    )
    client, store, _ = make_client(identity)
    response = client.post(
        "/v1/platform/worker-control",
        content=body,
        headers={"content-type": content_type},
    )
    assert response.status_code == expected_status
    assert store.calls == []


def test_control_endpoint_supports_async_trusted_identity_resolver() -> None:
    identity = MarketplaceIdentity(
        user_id="admin-async", tenant_id="platform-system", roles=("platform_admin",)
    )

    async def resolver(_request):
        return identity

    app = FastAPI()
    app.include_router(
        create_worker_control_router(
            FakeStore(), resolver, make_limiter(), platform_tenant_id="platform-system"
        )
    )
    response = TestClient(app).get("/v1/platform/worker-control")
    assert response.status_code == 200
    assert response.json()["enabled"] is True



def test_control_endpoint_rejects_deeply_nested_json_without_server_error(monkeypatch) -> None:
    import agentproof.worker_control_api as control_api

    # The production request cap is 2 KiB; widen it only in this test so the
    # JSON parser's recursion guard, rather than the body-size guard, is exercised.
    monkeypatch.setattr(control_api, "MAX_CONTROL_BODY_BYTES", 4096)
    identity = MarketplaceIdentity(
        user_id="admin-1", tenant_id="platform-system", roles=("platform_admin",)
    )
    client, store, _ = make_client(identity)
    body = (
        '{"enabled":false,"reason":"x","extra":'
        + ("[" * 1500)
        + "0"
        + ("]" * 1500)
        + "}"
    )
    response = client.post(
        "/v1/platform/worker-control",
        content=body,
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 400
    assert store.calls == []


@pytest.mark.parametrize(
    "identity",
    [
        MarketplaceIdentity(
            user_id="u" * 257, tenant_id="platform-system", roles=("platform_admin",)
        ),
        MarketplaceIdentity(
            user_id="admin-1", tenant_id="t" * 257, roles=("platform_admin",)
        ),
    ],
)
def test_control_endpoint_rejects_oversized_trusted_identity_fields(identity) -> None:
    client, store, limiter = make_client(identity)
    response = client.get("/v1/platform/worker-control")
    assert response.status_code == 401
    assert store.calls == []
    assert limiter.__dict__["calls"] == []


def test_router_rejects_oversized_platform_tenant_configuration() -> None:
    with pytest.raises(ValueError, match="platform_tenant_id"):
        create_worker_control_router(
            FakeStore(),
            lambda _request: MarketplaceIdentity(
                user_id="admin-1", tenant_id="platform-system", roles=("platform_admin",)
            ),
            make_limiter(),
            platform_tenant_id="p" * 257,
        )
