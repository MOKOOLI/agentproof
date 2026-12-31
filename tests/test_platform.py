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


def test_platform_separates_api_and_worker_database_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import agentproof.platform as platform_module

    class FakeRegistry:
        def __init__(self, dsn: str, **_kwargs: object) -> None:
            self.dsn = dsn

    class FakeRunStore:
        def __init__(self, dsn: str) -> None:
            self.dsn = dsn

    class FakePlanStore:
        def __init__(self, dsn: str) -> None:
            self.dsn = dsn

    class FakeApprovalStore:
        def __init__(self, run_store: FakeRunStore) -> None:
            self.run_store = run_store

    class FakeResumeStore:
        def __init__(self, run_store: FakeRunStore, plan_store: FakePlanStore) -> None:
            self.run_store = run_store
            self.plan_store = plan_store

    class FakeExecutor:
        def __init__(self, *args: object, **_kwargs: object) -> None:
            self.run_store = args[0]
            self.registry = args[1]
            self.plan_store = args[2]
            self.approval_store = args[3] if len(args) > 3 else None
            self.resume_store = args[4] if len(args) > 4 else None

    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserRunStore",
        lambda dsn, **_kwargs: FakeRunStore(dsn),
    )
    monkeypatch.setattr(platform_module, "PostgresAgentRegistry", FakeRegistry)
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
        lambda run_store, plan_store: FakeResumeStore(run_store, plan_store),
    )
    monkeypatch.setattr(
        platform_module, "PostgresBrowserJobQueue", lambda dsn, **_kwargs: FakeRunStore(dsn)
    )
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserOutboxDispatcher",
        lambda dsn, **_kwargs: FakeRunStore(dsn),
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
    class FakeWorker:
        def __init__(self, *_args: object, **kwargs: object) -> None:
            self.heartbeat_interval_seconds = kwargs["heartbeat_interval_seconds"]
            self.execution_enabled = kwargs["execution_enabled"]

    monkeypatch.setattr(platform_module, "LeasedBrowserWorker", FakeWorker)
    monkeypatch.setattr(
        platform_module, "BrowserWorkerService", lambda *_a, **_k: object()
    )

    components = create_platform(
        dsn="postgresql://api-control-plane-role",
        worker_dsn="postgresql://browser-worker-role",
        marketplace_api_dsn="postgresql://marketplace-api-role",
        marketplace_worker_dsn="postgresql://marketplace-worker-role",
        identity_resolver=lambda _request: None,
        runtime_context_factory=lambda *_args: None,
        tenant_ids=lambda: (),
        worker_id="worker-1",
    )

    assert components.run_store.dsn == "postgresql://api-control-plane-role"
    assert components.rate_limiter is not None
    assert components.rate_limiter.dsn == "postgresql://api-control-plane-role"
    assert components.execution_gate is not None
    assert components.worker_execution_gate is not None
    assert components.worker_admission_gate is not None
    assert components.worker.heartbeat_interval_seconds <= 5.0
    assert components.plan_store.dsn == "postgresql://api-control-plane-role"
    assert components.worker_run_store.dsn == "postgresql://browser-worker-role"
    assert components.worker_plan_store.dsn == "postgresql://browser-worker-role"
    assert components.worker_approval_store.run_store is components.worker_run_store
    assert components.worker_resume_store.run_store is components.worker_run_store
    assert components.worker_resume_store.plan_store is components.worker_plan_store
    assert components.queue.dsn == "postgresql://browser-worker-role"
    assert components.dispatcher.dsn == "postgresql://browser-worker-role"
    assert components.registry.dsn == "postgresql://marketplace-api-role"
    assert components.worker_registry.dsn == "postgresql://marketplace-worker-role"
    assert components.executor_router.run_executor.run_store is components.worker_run_store
    assert components.executor_router.run_executor.registry is components.worker_registry
    assert components.executor_router.resume_executor.run_store is components.worker_run_store
    assert components.executor_router.resume_executor.registry is components.worker_registry


def test_platform_reuses_api_store_objects_when_worker_dsn_is_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agentproof.platform as platform_module

    class FakeRunStore:
        pass

    class FakePlanStore:
        pass

    class FakeApprovalStore:
        def __init__(self, run_store: object) -> None:
            self.run_store = run_store

    class FakeResumeStore:
        def __init__(self, run_store: object, plan_store: object) -> None:
            self.run_store = run_store
            self.plan_store = plan_store

    class FakeRegistry:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

    monkeypatch.setattr(platform_module, "PostgresBrowserRunStore", lambda *_a, **_k: FakeRunStore())
    monkeypatch.setattr(platform_module, "PostgresAgentRegistry", FakeRegistry)
    monkeypatch.setattr(platform_module, "PostgresBrowserPlanStore", lambda *_a, **_k: FakePlanStore())
    monkeypatch.setattr(platform_module, "PostgresBrowserApprovalStore", FakeApprovalStore)
    monkeypatch.setattr(
        platform_module,
        "PostgresBrowserApprovalResumeStore",
        FakeResumeStore,
    )
    monkeypatch.setattr(platform_module, "PostgresBrowserJobQueue", lambda *_a, **_k: object())
    monkeypatch.setattr(platform_module, "PostgresBrowserOutboxDispatcher", lambda *_a, **_k: object())
    monkeypatch.setattr(platform_module, "TrustedBrowserExecutor", lambda *_a, **_k: object())
    monkeypatch.setattr(platform_module, "TrustedBrowserResumeExecutor", lambda *_a, **_k: object())
    monkeypatch.setattr(platform_module, "BrowserExecutorRouter", lambda *_a, **_k: object())
    monkeypatch.setattr(platform_module, "LeasedBrowserWorker", lambda *_a, **_k: object())
    monkeypatch.setattr(platform_module, "BrowserWorkerService", lambda *_a, **_k: object())

    components = create_platform(
        dsn="postgresql://same-role",
        identity_resolver=lambda _request: None,
        runtime_context_factory=lambda *_args: None,
        tenant_ids=lambda: (),
        worker_id="worker-1",
    )

    assert components.worker_run_store is components.run_store
    assert components.worker_plan_store is components.plan_store
    assert components.worker_approval_store is components.approval_store
    assert components.worker_resume_store is components.resume_store


def test_platform_rejects_blank_optional_database_dsns_before_connecting() -> None:
    with pytest.raises(ValueError, match="marketplace_api_dsn"):
        create_platform(
            dsn="postgresql://unused",
            marketplace_api_dsn=" ",
            identity_resolver=lambda _request: None,
            runtime_context_factory=lambda *_args: None,
            tenant_ids=lambda: (),
            worker_id="worker-1",
        )
    with pytest.raises(ValueError, match="worker_dsn"):
        create_platform(
            dsn="postgresql://unused",
            worker_dsn=" ",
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
