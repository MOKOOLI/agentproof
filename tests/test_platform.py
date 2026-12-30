from __future__ import annotations

import pytest

from agentproof.platform import create_platform


def test_platform_requires_trusted_configuration_before_connecting() -> None:
    with pytest.raises(ValueError, match="dsn"):
        create_platform(
            dsn=" ",
            identity_resolver=lambda _request: None,
            runtime_context_factory=lambda *_args: None,
            tenant_ids=lambda: (),
            worker_id="worker-1",
        )


def test_platform_rejects_missing_identity_resolver_before_connecting() -> None:
    with pytest.raises(ValueError, match="identity_resolver"):
        create_platform(
            dsn="postgresql://unused",
            identity_resolver=None,  # type: ignore[arg-type]
            runtime_context_factory=lambda *_args: None,
            tenant_ids=lambda: (),
            worker_id="worker-1",
        )


def test_platform_rejects_untrusted_tenant_enumerator_before_connecting() -> None:
    with pytest.raises(ValueError, match="tenant_ids"):
        create_platform(
            dsn="postgresql://unused",
            identity_resolver=lambda _request: None,
            runtime_context_factory=lambda *_args: None,
            tenant_ids=["tenant-a"],  # type: ignore[arg-type]
            worker_id="worker-1",
        )


def test_platform_separates_marketplace_api_and_worker_registry_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import agentproof.platform as platform_module

    class FakeRegistry:
        def __init__(self, dsn: str, **_kwargs: object) -> None:
            self.dsn = dsn

    class FakeRunStore:
        pass

    class FakePlanStore:
        pass

    class FakeApprovalStore:
        def __init__(self, run_store: object) -> None:
            self.run_store = run_store

    class FakeExecutor:
        def __init__(self, *args: object, **_kwargs: object) -> None:
            self.registry = args[1]

    monkeypatch.setattr(
        platform_module, "PostgresBrowserRunStore", lambda *_a, **_k: FakeRunStore()
    )
    monkeypatch.setattr(platform_module, "PostgresAgentRegistry", FakeRegistry)
    monkeypatch.setattr(
        platform_module, "PostgresBrowserPlanStore", lambda *_a, **_k: FakePlanStore()
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserApprovalStore",
        lambda run_store: FakeApprovalStore(run_store),
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserApprovalResumeStore",
        lambda *_a, **_k: object(),
    )
    monkeypatch.setattr(
        platform_module, "PostgresBrowserJobQueue", lambda *_a, **_k: object()
    )
    monkeypatch.setattr(
        platform_module, "PostgresBrowserOutboxDispatcher", lambda *_a, **_k: object()
    )
    monkeypatch.setattr(platform_module, "TrustedBrowserExecutor", FakeExecutor)
    monkeypatch.setattr(platform_module, "TrustedBrowserResumeExecutor", FakeExecutor)
    monkeypatch.setattr(
        platform_module,
        "BrowserExecutorRouter",
        lambda run_executor, resume_executor, **_kwargs: SimpleNamespace(
            run_executor=run_executor, resume_executor=resume_executor
        ),
    )
    monkeypatch.setattr(
        platform_module, "LeasedBrowserWorker", lambda *_a, **_k: object()
    )
    monkeypatch.setattr(
        platform_module, "BrowserWorkerService", lambda *_a, **_k: object()
    )

    components = create_platform(
        dsn="postgresql://control-plane-role",
        marketplace_api_dsn="postgresql://marketplace-api-role",
        marketplace_worker_dsn="postgresql://marketplace-worker-role",
        identity_resolver=lambda _request: None,
        runtime_context_factory=lambda *_args: None,
        tenant_ids=lambda: (),
        worker_id="worker-1",
    )

    assert components.registry.dsn == "postgresql://marketplace-api-role"
    assert components.worker_registry.dsn == "postgresql://marketplace-worker-role"
    assert components.executor_router.run_executor.registry is components.worker_registry
    assert components.executor_router.resume_executor.registry is components.worker_registry


def test_platform_rejects_blank_optional_database_dsn_before_connecting() -> None:
    with pytest.raises(ValueError, match="marketplace_api_dsn"):
        create_platform(
            dsn="postgresql://unused",
            marketplace_api_dsn=" ",
            identity_resolver=lambda _request: None,
            runtime_context_factory=lambda *_args: None,
            tenant_ids=lambda: (),
            worker_id="worker-1",
        )


def test_oidc_platform_rejects_blank_membership_dsn_before_connecting() -> None:
    from agentproof.platform import create_oidc_platform

    with pytest.raises(ValueError, match="membership_dsn"):
        create_oidc_platform(
            dsn="postgresql://unused",
            membership_dsn="",
            issuer="https://identity.example.test/",
            audience="agentproof-api",
            jwks_url="https://identity.example.test/jwks",
            runtime_context_factory=lambda *_args: None,
            tenant_ids=lambda: (),
            worker_id="worker-1",
        )
