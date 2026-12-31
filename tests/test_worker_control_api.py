from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentproof.marketplace_api import MarketplaceIdentity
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


class FakeLimiter:
    limits = {"worker.control": (10, 60)}

    def __init__(self, decision: Decision | None = None, fail: bool = False) -> None:
        self.decision = decision or Decision()
        self.fail = fail
        self.calls: list[tuple[str, str, str]] = []

    def check(self, tenant_id: str, user_id: str, bucket: str) -> Decision:
        self.calls.append((tenant_id, user_id, bucket))
        if self.fail:
            raise RuntimeError("limiter unavailable")
        return self.decision


def make_client(identity: MarketplaceIdentity | None, store: FakeStore | None = None,
                limiter: FakeLimiter | None = None) -> tuple[TestClient, FakeStore, FakeLimiter]:
    actual_store = store or FakeStore()
    actual_limiter = limiter or FakeLimiter()
    app = FastAPI()
    app.include_router(
        create_worker_control_router(
            actual_store,
            lambda _request: identity,
            actual_limiter,
        )
    )
    return TestClient(app), actual_store, actual_limiter


def test_platform_admin_can_read_and_pause_with_audited_actor() -> None:
    identity = MarketplaceIdentity(
        user_id="admin-7", tenant_id="tenant-platform", roles=("platform_admin",)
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
    assert limiter.calls == [
        ("tenant-platform", "admin-7", "worker.control"),
        ("tenant-platform", "admin-7", "worker.control"),
    ]


def test_missing_identity_and_non_admin_are_rejected() -> None:
    client, _, _ = make_client(None)
    assert client.get("/v1/platform/worker-control").status_code == 401

    identity = MarketplaceIdentity(
        user_id="user-1", tenant_id="tenant-a", roles=("publisher",)
    )
    client, _, limiter = make_client(identity)
    assert client.get("/v1/platform/worker-control").status_code == 403
    assert limiter.calls == []


def test_rate_limit_and_limiter_outage_fail_closed() -> None:
    identity = MarketplaceIdentity(
        user_id="admin-1", tenant_id="tenant-a", roles=("platform_admin",)
    )
    client, _, _ = make_client(identity, limiter=FakeLimiter(Decision(False, 23)))
    limited = client.get("/v1/platform/worker-control")
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "23"

    client, _, _ = make_client(identity, limiter=FakeLimiter(fail=True))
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
        user_id="admin-1", tenant_id="tenant-a", roles=("platform_admin",)
    )
    client, store, _ = make_client(identity)
    response = client.post("/v1/platform/worker-control", json=body)
    assert response.status_code == 422
    assert store.calls == []


def test_database_outage_fails_closed() -> None:
    identity = MarketplaceIdentity(
        user_id="admin-1", tenant_id="tenant-a", roles=("platform_admin",)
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
    class MissingBucket:
        limits = {"browser.run.create": (1, 60)}

        def check(self, *_args: str) -> Decision:
            return Decision()

    store = FakeStore()
    with pytest.raises(ValueError, match="worker.control"):
        create_worker_control_router(
            store,
            lambda _request: MarketplaceIdentity(
                user_id="admin-1", tenant_id="tenant-a", roles=("platform_admin",)
            ),
            MissingBucket(),
        )
