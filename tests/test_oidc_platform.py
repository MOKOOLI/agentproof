from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import agentproof.platform as platform_module
from agentproof.marketplace_api import MarketplaceIdentity
from agentproof.platform import create_oidc_platform
from agentproof.postgres_memberships import AmbiguousMembershipError


class FakeJwksClient:
    def get_signing_key_from_jwt(self, _token: str) -> SimpleNamespace:
        return SimpleNamespace(key="verified-public-key")


class FakeMembershipStore:
    def __init__(self) -> None:
        self.active = True
        self.ambiguous = False

    def resolve_identity(self, issuer: str, subject: str) -> MarketplaceIdentity | None:
        assert issuer == "https://identity.example.test/"
        assert subject == "user-123"
        if self.ambiguous:
            raise AmbiguousMembershipError("multiple active tenants")
        if not self.active:
            return None
        return MarketplaceIdentity(
            user_id=subject,
            publisher_id=None,
            tenant_id="tenant-from-database",
            roles=("viewer",),
        )


class FakeRunStore:
    def __init__(self, dsn: str = "") -> None:
        self.dsn = dsn
        self.list_runs_calls: list[tuple[Any, ...]] = []

    def list_runs(self, tenant_id: str, **kwargs: Any) -> list[Any]:
        self.list_runs_calls.append((tenant_id, kwargs))
        return []


class FakeRegistry:
    def __init__(self, dsn: str = "") -> None:
        self.dsn = dsn

    def list_versions(self, **_kwargs: Any) -> list[Any]:
        return []


class FakePlanStore:
    def __init__(self, dsn: str = "") -> None:
        self.dsn = dsn


class FakeApprovalStore:
    def __init__(self, run_store: FakeRunStore) -> None:
        self.run_store = run_store


class FakeResumeStore:
    def __init__(self, run_store: FakeRunStore, plan_store: FakePlanStore) -> None:
        self.run_store = run_store
        self.plan_store = plan_store


class FakeStore:
    def __init__(self, dsn: str = "") -> None:
        self.dsn = dsn


def patch_platform_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserRunStore",
        lambda dsn, **_kwargs: FakeRunStore(dsn),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresAgentRegistry",
        lambda dsn, **_kwargs: FakeRegistry(dsn),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserPlanStore",
        lambda dsn, **_kwargs: FakePlanStore(dsn),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserApprovalStore",
        lambda run_store: FakeApprovalStore(run_store),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserApprovalResumeStore",
        lambda run_store, plan_store=None, **_kwargs: FakeResumeStore(
            run_store, plan_store
        ),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserJobQueue",
        lambda dsn, **_kwargs: FakeStore(dsn),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresWorkerControlStore",
        lambda dsn, **_kwargs: FakeStore(dsn),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserOutboxDispatcher",
        lambda dsn, **_kwargs: FakeStore(dsn),
    )
    monkeypatch.setattr(platform_module, "TrustedBrowserExecutor", lambda *_a, **_k: FakeStore())
    monkeypatch.setattr(platform_module, "TrustedBrowserResumeExecutor", lambda *_a, **_k: FakeStore())
    monkeypatch.setattr(platform_module, "BrowserExecutorRouter", lambda *_a, **_k: FakeStore())
    monkeypatch.setattr(platform_module, "LeasedBrowserWorker", lambda *_a, **_k: FakeStore())
    monkeypatch.setattr(platform_module, "BrowserWorkerService", lambda *_a, **_k: FakeStore())


def install_verified_jwt(monkeypatch: pytest.MonkeyPatch) -> None:
    def decode(_token: str, _key: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "iss": "https://identity.example.test/",
            "aud": "agentproof-api",
            "sub": "user-123",
            "iat": 1_700_000_000,
            "exp": 1_700_003_600,
            # These attacker-controlled authorization claims must be ignored.
            "tenant_id": "attacker-tenant",
            "roles": ["publisher", "tenant_admin"],
            "publisher_id": "attacker-publisher",
        }

    monkeypatch.setitem(sys.modules, "jwt", SimpleNamespace(decode=decode))


def build_client(
    monkeypatch: pytest.MonkeyPatch, membership_store: FakeMembershipStore
) -> tuple[TestClient, Any]:
    patch_platform_stores(monkeypatch)
    install_verified_jwt(monkeypatch)
    components = create_oidc_platform(
        dsn="postgresql://unused",
        issuer="https://identity.example.test/",
        audience="agentproof-api",
        jwks_url="https://identity.example.test/.well-known/jwks.json",
        runtime_context_factory=lambda *_args: None,
        tenant_ids=lambda: ("tenant-from-database",),
        worker_id="test-worker",
        membership_store=membership_store,
        jwks_client=FakeJwksClient(),
    )
    return TestClient(components.app), components


def test_oidc_platform_wires_membership_to_both_apis_and_honors_revocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    membership_store = FakeMembershipStore()
    client, components = build_client(monkeypatch, membership_store)
    headers = {"Authorization": "Bearer signed-token"}

    response = client.get("/v1/browser/runs", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"items": [], "count": 0, "next_cursor": None}
    assert components.run_store.list_runs_calls[0][0] == "tenant-from-database"

    # The JWT claims say publisher, but the database membership says viewer.
    publish = client.post(
        "/v1/marketplace/agents",
        headers={**headers, "Content-Type": "application/zip"},
        content=b"not-a-package",
    )
    assert publish.status_code == 403
    assert publish.json()["detail"] == "Publisher role required"

    membership_store.active = False
    revoked = client.get("/v1/marketplace/agents", headers=headers)
    assert revoked.status_code == 401


def test_oidc_platform_rejects_ambiguous_membership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    membership_store = FakeMembershipStore()
    membership_store.ambiguous = True
    client, _components = build_client(monkeypatch, membership_store)

    response = client.get(
        "/v1/marketplace/agents",
        headers={"Authorization": "Bearer signed-token"},
    )
    assert response.status_code == 401


def test_oidc_platform_uses_separate_database_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_platform_stores(monkeypatch)
    membership_dsns: list[str] = []
    monkeypatch.setattr(
        platform_module,
        "PostgresMembershipStore",
        lambda dsn, **_kwargs: (
            membership_dsns.append(dsn) or FakeMembershipStore()
        ),
    )

    components = create_oidc_platform(
        dsn="postgresql://api-control-plane-role",
        membership_dsn="postgresql://oidc-readonly-role",
        worker_dsn="postgresql://browser-worker-role",
        marketplace_api_dsn="postgresql://marketplace-api-role",
        marketplace_worker_dsn="postgresql://marketplace-worker-role",
        issuer="https://identity.example.test/",
        audience="agentproof-api",
        jwks_url="https://identity.example.test/.well-known/jwks.json",
        runtime_context_factory=lambda *_args: None,
        tenant_ids=lambda: ("tenant-from-database",),
        worker_id="test-worker",
        jwks_client=FakeJwksClient(),
    )

    assert membership_dsns == ["postgresql://oidc-readonly-role"]
    assert components.registry.dsn == "postgresql://marketplace-api-role"
    assert components.worker_registry.dsn == "postgresql://marketplace-worker-role"
    assert components.worker_run_store.dsn == "postgresql://browser-worker-role"
    assert components.worker_plan_store.dsn == "postgresql://browser-worker-role"
    assert components.queue.dsn == "postgresql://browser-worker-role"
    assert components.dispatcher.dsn == "postgresql://browser-worker-role"
    assert components.membership_store is not None


def test_worker_only_platform_wires_durable_admission_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentproof.platform import create_worker_platform

    patch_platform_stores(monkeypatch)
    components = create_worker_platform(
        dsn="postgresql://browser-worker-role",
        runtime_context_factory=lambda *_args: None,
        tenant_ids=lambda: ("tenant-a",),
        worker_id="worker-a",
    )

    assert components.worker_control_store is not None
    assert components.worker_control_store.dsn == "postgresql://browser-worker-role"
    assert components.queue.dsn == "postgresql://browser-worker-role"
