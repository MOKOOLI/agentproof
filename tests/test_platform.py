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
    queue_options: dict[str, object] = {}
    def fake_queue(dsn: str, **kwargs: object) -> FakeRunStore:
        queue_options.update(kwargs)
        return FakeRunStore(dsn)
    monkeypatch.setattr(platform_module, "PostgresBrowserJobQueue", fake_queue)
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
    monkeypatch.setattr(
        platform_module, "LeasedBrowserWorker", lambda *_a, **_k: object()
    )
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
    assert components.plan_store.dsn == "postgresql://api-control-plane-role"
    assert components.worker_run_store.dsn == "postgresql://browser-worker-role"
    assert components.worker_plan_store.dsn == "postgresql://browser-worker-role"
    assert components.worker_approval_store.run_store is components.worker_run_store
    assert components.worker_resume_store.run_store is components.worker_run_store
    assert components.worker_resume_store.plan_store is components.worker_plan_store
    assert components.queue.dsn == "postgresql://browser-worker-role"
    assert queue_options == {
        "connect_timeout": 10,
        "enforce_worker_control": True,
        "requeue_expired_leases": False,
    }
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



def test_worker_only_factory_enforces_durable_control_and_safe_queue_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import agentproof.platform as platform_module

    captured: dict[str, object] = {}

    class FakeStore:
        def __init__(self, dsn: str, **_kwargs: object) -> None:
            self.dsn = dsn

    class FakeApprovalStore:
        def __init__(self, run_store: FakeStore) -> None:
            self.run_store = run_store

    class FakeResumeStore:
        def __init__(self, run_store: FakeStore, *, plan_store: FakeStore) -> None:
            self.run_store = run_store
            self.plan_store = plan_store

    class FakeQueue(FakeStore):
        def __init__(self, dsn: str, **kwargs: object) -> None:
            super().__init__(dsn)
            captured["queue_options"] = kwargs

    class FakeService:
        def __init__(self, *args: object, **kwargs: object) -> None:
            captured["service_args"] = args
            captured["service_options"] = kwargs

    class FakeExecutor:
        def __init__(self, *args: object, **_kwargs: object) -> None:
            self.run_store = args[0]
            self.registry = args[1]
            self.plan_store = args[2]

    class FakeRouter:
        def __init__(self, run_executor: object, resume_executor: object, **_kwargs: object) -> None:
            self.run_executor = run_executor
            self.resume_executor = resume_executor

    monkeypatch.setattr(platform_module, "PostgresBrowserRunStore", FakeStore)
    monkeypatch.setattr(platform_module, "PostgresBrowserPlanStore", FakeStore)
    monkeypatch.setattr(platform_module, "PostgresBrowserApprovalStore", FakeApprovalStore)
    monkeypatch.setattr(platform_module, "PostgresBrowserApprovalResumeStore", FakeResumeStore)
    monkeypatch.setattr(platform_module, "PostgresAgentRegistry", FakeStore)
    monkeypatch.setattr(platform_module, "PostgresWorkerControlStore", FakeStore)
    monkeypatch.setattr(platform_module, "PostgresBrowserJobQueue", FakeQueue)
    monkeypatch.setattr(platform_module, "PostgresBrowserOutboxDispatcher", FakeStore)
    monkeypatch.setattr(platform_module, "TrustedBrowserExecutor", FakeExecutor)
    monkeypatch.setattr(platform_module, "TrustedBrowserResumeExecutor", FakeExecutor)
    monkeypatch.setattr(platform_module, "BrowserExecutorRouter", FakeRouter)
    monkeypatch.setattr(
        platform_module,
        "LeasedBrowserWorker",
        lambda queue, **_kwargs: SimpleNamespace(queue=queue),
    )
    monkeypatch.setattr(platform_module, "BrowserWorkerService", FakeService)

    components = platform_module.create_worker_platform(
        dsn="postgresql://worker-state-role",
        marketplace_worker_dsn="postgresql://marketplace-readonly-role",
        runtime_context_factory=lambda *_args: None,
        tenant_ids=lambda: ("tenant-a",),
        worker_id="worker-a",
    )

    assert components.worker_run_store.dsn == "postgresql://worker-state-role"
    assert components.worker_plan_store.dsn == "postgresql://worker-state-role"
    assert components.registry.dsn == "postgresql://marketplace-readonly-role"
    assert components.queue.dsn == "postgresql://worker-state-role"
    assert captured["queue_options"] == {
        "connect_timeout": 10,
        "enforce_worker_control": True,
        "requeue_expired_leases": False,
    }
    service_options = captured["service_options"]
    assert isinstance(service_options, dict)
    assert service_options["control_store"].dsn == "postgresql://worker-state-role"
    assert components.executor_router.run_executor.run_store is components.worker_run_store
    assert components.executor_router.resume_executor.run_store is components.worker_run_store
    assert components.executor_router.run_executor.registry is components.registry
    assert components.executor_router.resume_executor.registry is components.registry
    assert not hasattr(components, "app")
