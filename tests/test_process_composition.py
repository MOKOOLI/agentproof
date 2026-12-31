from __future__ import annotations

from typing import Any

import pytest
from fastapi import APIRouter

import agentproof.platform as platform_module
from agentproof.platform import create_api_platform, create_oidc_api_platform, create_worker_platform


class FakeStore:
    def __init__(self, dsn: str = "") -> None:
        self.dsn = dsn


class FakeApprovalStore:
    def __init__(self, run_store: FakeStore) -> None:
        self.run_store = run_store


class FakeResumeStore:
    def __init__(self, run_store: FakeStore, plan_store: FakeStore) -> None:
        self.run_store = run_store
        self.plan_store = plan_store


class FakeMembershipStore:
    def resolve_identity(self, _issuer: str, _subject: str) -> None:
        return None


def patch_api_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserRunStore",
        lambda dsn, **_kwargs: FakeStore(dsn),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserPlanStore",
        lambda dsn, **_kwargs: FakeStore(dsn),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserApprovalStore",
        lambda run_store: FakeApprovalStore(run_store),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserApprovalResumeStore",
        lambda run_store, plan_store: FakeResumeStore(run_store, plan_store),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresAgentRegistry",
        lambda dsn, **_kwargs: FakeStore(dsn),
    )
    monkeypatch.setattr(
        platform_module,
        "create_browser_router",
        lambda *_args, **_kwargs: APIRouter(),
    )
    monkeypatch.setattr(
        platform_module,
        "create_marketplace_router",
        lambda *_args, **_kwargs: APIRouter(),
    )


def test_api_only_factory_does_not_construct_worker_components(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_api_stores(monkeypatch)

    def unexpected(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("API-only factory must not construct worker components")

    monkeypatch.setattr(platform_module, "PostgresBrowserJobQueue", unexpected)
    monkeypatch.setattr(platform_module, "PostgresBrowserOutboxDispatcher", unexpected)
    monkeypatch.setattr(platform_module, "TrustedBrowserExecutor", unexpected)
    monkeypatch.setattr(platform_module, "TrustedBrowserResumeExecutor", unexpected)
    monkeypatch.setattr(platform_module, "BrowserWorkerService", unexpected)

    components = create_api_platform(
        dsn="postgresql://api-role",
        marketplace_api_dsn="postgresql://marketplace-api-role",
        identity_resolver=lambda _request: None,
    )

    assert components.run_store.dsn == "postgresql://api-role"
    assert components.registry.dsn == "postgresql://marketplace-api-role"
    assert not hasattr(components, "worker_service")
    assert not hasattr(components, "queue")


def test_oidc_api_factory_uses_only_membership_and_api_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_api_stores(monkeypatch)
    membership_dsns: list[str] = []
    monkeypatch.setattr(
        platform_module,
        "PostgresMembershipStore",
        lambda dsn, **_kwargs: (
            membership_dsns.append(dsn) or FakeMembershipStore()
        ),
    )

    components = create_oidc_api_platform(
        dsn="postgresql://api-role",
        membership_dsn="postgresql://oidc-readonly-role",
        marketplace_api_dsn="postgresql://marketplace-api-role",
        issuer="https://identity.example.test/",
        audience="agentproof-api",
        jwks_url="https://identity.example.test/.well-known/jwks.json",
    )

    assert membership_dsns == ["postgresql://oidc-readonly-role"]
    assert components.registry.dsn == "postgresql://marketplace-api-role"
    assert components.oidc_authenticator is not None
    assert components.membership_store is not None
    assert not hasattr(components, "worker_service")


def test_worker_only_factory_does_not_construct_public_api_or_oidc_components(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserRunStore",
        lambda dsn, **_kwargs: FakeStore(dsn),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserPlanStore",
        lambda dsn, **_kwargs: FakeStore(dsn),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserApprovalStore",
        lambda run_store: FakeApprovalStore(run_store),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserApprovalResumeStore",
        lambda run_store, plan_store: FakeResumeStore(run_store, plan_store),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresAgentRegistry",
        lambda dsn, **_kwargs: FakeStore(dsn),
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
    monkeypatch.setattr(
        platform_module,
        "TrustedBrowserExecutor",
        lambda *_args, **_kwargs: FakeStore(),
    )
    monkeypatch.setattr(
        platform_module,
        "TrustedBrowserResumeExecutor",
        lambda *_args, **_kwargs: FakeStore(),
    )
    monkeypatch.setattr(
        platform_module,
        "BrowserExecutorRouter",
        lambda *_args, **_kwargs: FakeStore(),
    )
    monkeypatch.setattr(
        platform_module,
        "LeasedBrowserWorker",
        lambda *_args, **_kwargs: FakeStore(),
    )
    monkeypatch.setattr(
        platform_module,
        "BrowserWorkerService",
        lambda *_args, **_kwargs: FakeStore(),
    )

    def unexpected(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("worker-only factory must not construct API/OIDC components")

    monkeypatch.setattr(platform_module, "PostgresMembershipStore", unexpected)
    monkeypatch.setattr(platform_module, "create_browser_router", unexpected)
    monkeypatch.setattr(platform_module, "create_marketplace_router", unexpected)

    components = create_worker_platform(
        dsn="postgresql://browser-worker-role",
        marketplace_worker_dsn="postgresql://marketplace-worker-role",
        runtime_context_factory=lambda *_args: None,
        tenant_ids=lambda: ("tenant-a",),
        worker_id="worker-1",
    )

    assert components.run_store.dsn == "postgresql://browser-worker-role"
    assert components.registry.dsn == "postgresql://marketplace-worker-role"
    assert components.queue.dsn == "postgresql://browser-worker-role"
    assert components.dispatcher.dsn == "postgresql://browser-worker-role"
    assert not hasattr(components, "app")
    assert not hasattr(components, "membership_store")
