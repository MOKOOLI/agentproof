"""Explicit composition root for the AgentProof hosted control plane.

This module wires PostgreSQL stores, trusted identity resolution, isolated
runtime factories, queue dispatch, and both executor paths. It intentionally
does not invent an identity provider, run migrations, or claim that a
container runtime/network firewall has been provisioned.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from agentproof.browser_api import create_browser_router
from agentproof.browser_executor_router import BrowserExecutorRouter
from agentproof.browser_outbox import PostgresBrowserOutboxDispatcher
from agentproof.browser_queue import PostgresBrowserJobQueue
from agentproof.browser_worker_service import (
    BrowserWorkerService,
    TenantProvider,
    WorkerAdmissionGate,
)
from agentproof.api_rate_limits import PostgresBrowserRateLimiter
from agentproof.control_plane import PostgresBrowserExecutionGate
from agentproof.distributed_worker import LeasedBrowserWorker
from agentproof.marketplace_api import IdentityResolver, create_marketplace_router
from agentproof.oidc_auth import OIDCAuthenticator
from agentproof.postgres_browser_approvals import PostgresBrowserApprovalStore
from agentproof.postgres_browser_plans import PostgresBrowserPlanStore
from agentproof.postgres_browser_resume import PostgresBrowserApprovalResumeStore
from agentproof.postgres_browser_runs import PostgresBrowserRunStore
from agentproof.postgres_memberships import PostgresMembershipStore
from agentproof.postgres_registry import PostgresAgentRegistry
from agentproof.trusted_browser_executor import RuntimeContextFactory, TrustedBrowserExecutor
from agentproof.trusted_browser_resume_executor import TrustedBrowserResumeExecutor


@dataclass(frozen=True, slots=True)
class PlatformComponents:
    """Fully wired API and worker components for one deployment."""

    app: Any
    run_store: PostgresBrowserRunStore
    registry: PostgresAgentRegistry
    worker_registry: PostgresAgentRegistry
    plan_store: PostgresBrowserPlanStore
    approval_store: PostgresBrowserApprovalStore
    resume_store: PostgresBrowserApprovalResumeStore
    worker_run_store: PostgresBrowserRunStore
    worker_plan_store: PostgresBrowserPlanStore
    worker_approval_store: PostgresBrowserApprovalStore
    worker_resume_store: PostgresBrowserApprovalResumeStore
    queue: PostgresBrowserJobQueue
    dispatcher: PostgresBrowserOutboxDispatcher
    worker: LeasedBrowserWorker
    executor_router: BrowserExecutorRouter
    worker_service: BrowserWorkerService
    worker_admission_gate: WorkerAdmissionGate
    oidc_authenticator: OIDCAuthenticator | None = None
    membership_store: Any | None = None
    rate_limiter: PostgresBrowserRateLimiter | None = None
    execution_gate: PostgresBrowserExecutionGate | None = None
    worker_execution_gate: PostgresBrowserExecutionGate | None = None


def _optional_dsn(name: str, value: str | None) -> str | None:
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"{name} must be a non-empty PostgreSQL connection string")
    return value


def create_platform(
    *,
    dsn: str,
    identity_resolver: IdentityResolver,
    runtime_context_factory: RuntimeContextFactory,
    tenant_ids: TenantProvider,
    worker_id: str,
    connect_timeout: int = 10,
    lease_seconds: int = 90,
    idle_sleep_seconds: float = 1.0,
    worker_dsn: str | None = None,
    marketplace_api_dsn: str | None = None,
    marketplace_worker_dsn: str | None = None,
) -> PlatformComponents:
    """Build the PostgreSQL-backed FastAPI app and its matching worker.

    dsn configures API-side browser run, plan, approval, and resume stores.
    worker_dsn configures the corresponding worker-side stores, queue, and
    outbox dispatcher. It must point to the same database/schema as dsn but
    use a separate least-privilege worker credential. If omitted, the API
    store objects and dsn are reused for backward compatibility.

    Optional Marketplace DSNs split publisher-facing API writes from the
    worker's read-only registry access. If omitted, the API registry uses dsn;
    the worker registry uses worker_dsn when supplied, otherwise the API
    registry DSN.

    The caller must provide a resolver that verifies real sessions/tokens and
    tenant membership, plus a runtime factory that creates a fresh isolated
    browser context and a manifest-bound policy engine for every invocation.
    All SQL migrations must be applied before startup; runtime constructors
    do not create or alter schema objects.
    """
    if not isinstance(dsn, str) or not dsn.strip():
        raise ValueError("dsn must be a non-empty PostgreSQL connection string")
    worker_dsn = _optional_dsn("worker_dsn", worker_dsn)
    marketplace_api_dsn = _optional_dsn("marketplace_api_dsn", marketplace_api_dsn)
    marketplace_worker_dsn = _optional_dsn(
        "marketplace_worker_dsn", marketplace_worker_dsn
    )
    if not callable(identity_resolver):
        raise ValueError("identity_resolver must be a trusted callable")
    if not callable(runtime_context_factory):
        raise ValueError("runtime_context_factory must be callable")
    if not callable(tenant_ids):
        raise ValueError("tenant_ids must be a trusted server-side callable")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ValueError("worker_id must be a non-empty string")

    run_store = PostgresBrowserRunStore(dsn, connect_timeout=connect_timeout)
    rate_limiter = PostgresBrowserRateLimiter(dsn, connect_timeout=connect_timeout)
    execution_gate = PostgresBrowserExecutionGate(dsn, connect_timeout=connect_timeout)
    plan_store = PostgresBrowserPlanStore(dsn, connect_timeout=connect_timeout)
    approval_store = PostgresBrowserApprovalStore(run_store)
    resume_store = PostgresBrowserApprovalResumeStore(
        run_store, plan_store=plan_store
    )

    worker_state_dsn = worker_dsn or dsn
    worker_execution_gate = PostgresBrowserExecutionGate(
        worker_state_dsn, connect_timeout=connect_timeout
    )
    if worker_state_dsn == dsn:
        worker_run_store = run_store
        worker_plan_store = plan_store
        worker_approval_store = approval_store
        worker_resume_store = resume_store
    else:
        worker_run_store = PostgresBrowserRunStore(
            worker_state_dsn, connect_timeout=connect_timeout
        )
        worker_plan_store = PostgresBrowserPlanStore(
            worker_state_dsn, connect_timeout=connect_timeout
        )
        worker_approval_store = PostgresBrowserApprovalStore(worker_run_store)
        worker_resume_store = PostgresBrowserApprovalResumeStore(
            worker_run_store, plan_store=worker_plan_store
        )

    api_registry_dsn = marketplace_api_dsn or dsn
    if marketplace_worker_dsn is not None:
        worker_registry_dsn = marketplace_worker_dsn
    elif worker_dsn is not None:
        worker_registry_dsn = worker_state_dsn
    else:
        worker_registry_dsn = api_registry_dsn
    registry = PostgresAgentRegistry(
        api_registry_dsn, connect_timeout=connect_timeout
    )
    worker_registry = (
        registry
        if worker_registry_dsn == api_registry_dsn
        else PostgresAgentRegistry(
            worker_registry_dsn, connect_timeout=connect_timeout
        )
    )

    queue = PostgresBrowserJobQueue(
        worker_state_dsn, connect_timeout=connect_timeout
    )
    dispatcher = PostgresBrowserOutboxDispatcher(
        worker_state_dsn, connect_timeout=connect_timeout
    )

    run_executor = TrustedBrowserExecutor(
        worker_run_store, worker_registry, worker_plan_store, runtime_context_factory
    )
    resume_executor = TrustedBrowserResumeExecutor(
        worker_run_store,
        worker_registry,
        worker_plan_store,
        worker_approval_store,
        worker_resume_store,
        runtime_context_factory,
        worker_id=worker_id,
    )
    executor_router = BrowserExecutorRouter(
        run_executor, resume_executor, worker_id=worker_id
    )
    worker = LeasedBrowserWorker(
        queue,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
        heartbeat_interval_seconds=min(5.0, max(1.0, lease_seconds / 3)),
        execution_enabled=worker_execution_gate.is_enabled,
    )
    worker_admission_gate = WorkerAdmissionGate()
    worker_service = BrowserWorkerService(
        worker,
        executor_router,
        dispatcher,
        tenant_ids=tenant_ids,
        idle_sleep_seconds=idle_sleep_seconds,
        admission_gate=worker_admission_gate,
        execution_enabled=worker_execution_gate.is_enabled,
    )

    try:
        from fastapi import FastAPI
    except ImportError as exc:
        raise RuntimeError(
            "Hosted API support requires FastAPI; install agentproof[marketplace-api]"
        ) from exc

    app = FastAPI(title="AgentProof Control Plane", version="0.1.0")
    app.include_router(
        create_browser_router(
            run_store,
            registry,
            identity_resolver,
            approval_store,
            resume_store,
            plan_store=plan_store,
            rate_limiter=rate_limiter,
            execution_enabled=execution_gate.is_enabled,
        )
    )
    app.include_router(create_marketplace_router(registry, identity_resolver))

    return PlatformComponents(
        app=app,
        run_store=run_store,
        registry=registry,
        worker_registry=worker_registry,
        plan_store=plan_store,
        approval_store=approval_store,
        resume_store=resume_store,
        worker_run_store=worker_run_store,
        worker_plan_store=worker_plan_store,
        worker_approval_store=worker_approval_store,
        worker_resume_store=worker_resume_store,
        queue=queue,
        dispatcher=dispatcher,
        worker=worker,
        executor_router=executor_router,
        worker_service=worker_service,
        worker_admission_gate=worker_admission_gate,
        rate_limiter=rate_limiter,
        execution_gate=execution_gate,
        worker_execution_gate=worker_execution_gate,
    )


def create_oidc_platform(
    *,
    dsn: str,
    issuer: str,
    audience: str,
    jwks_url: str,
    runtime_context_factory: RuntimeContextFactory,
    tenant_ids: TenantProvider,
    worker_id: str,
    connect_timeout: int = 10,
    lease_seconds: int = 90,
    idle_sleep_seconds: float = 1.0,
    membership_store: Any | None = None,
    jwks_client: Any | None = None,
    membership_dsn: str | None = None,
    worker_dsn: str | None = None,
    marketplace_api_dsn: str | None = None,
    marketplace_worker_dsn: str | None = None,
) -> PlatformComponents:
    """Build the hosted platform with OIDC and separate API/worker stores.

    The OIDC issuer, audience, and JWKS URL are fixed deployment trust
    anchors. Tenant, roles, and publisher identity are read from the trusted
    membership store; claims and request headers cannot override them.
    When a subject has multiple active tenant memberships, authentication
    fails closed. Migrations must be applied before the service starts.

    membership_dsn may use a dedicated SELECT-only OIDC lookup role.
    worker_dsn must target the same database/schema as dsn but use a distinct
    worker role for browser state, queue, and outbox access. Marketplace API
    and worker DSNs may further narrow package publication vs read access.
    """
    membership_dsn = _optional_dsn("membership_dsn", membership_dsn)
    if membership_store is None:
        membership_store = PostgresMembershipStore(
            membership_dsn or dsn, connect_timeout=connect_timeout
        )
    resolver = getattr(membership_store, "resolve_identity", None)
    if not callable(resolver):
        raise ValueError("membership_store must provide resolve_identity")

    authenticator = OIDCAuthenticator(
        issuer=issuer,
        audience=audience,
        jwks_url=jwks_url,
        membership_resolver=resolver,
        jwks_client=jwks_client,
    )
    components = create_platform(
        dsn=dsn,
        identity_resolver=authenticator,
        runtime_context_factory=runtime_context_factory,
        tenant_ids=tenant_ids,
        worker_id=worker_id,
        connect_timeout=connect_timeout,
        lease_seconds=lease_seconds,
        idle_sleep_seconds=idle_sleep_seconds,
        worker_dsn=worker_dsn,
        marketplace_api_dsn=marketplace_api_dsn,
        marketplace_worker_dsn=marketplace_worker_dsn,
    )
    return replace(
        components,
        oidc_authenticator=authenticator,
        membership_store=membership_store,
    )


@dataclass(frozen=True, slots=True)
class ApiComponents:
    """API-only components; contains no worker queue or executor credentials."""

    app: Any
    run_store: PostgresBrowserRunStore
    registry: PostgresAgentRegistry
    plan_store: PostgresBrowserPlanStore
    approval_store: PostgresBrowserApprovalStore
    resume_store: PostgresBrowserApprovalResumeStore
    oidc_authenticator: OIDCAuthenticator | None = None
    membership_store: Any | None = None
    rate_limiter: PostgresBrowserRateLimiter | None = None
    execution_gate: PostgresBrowserExecutionGate | None = None


@dataclass(frozen=True, slots=True)
class WorkerComponents:
    """Worker-only components; contains no public FastAPI app or OIDC store."""

    run_store: PostgresBrowserRunStore
    registry: PostgresAgentRegistry
    plan_store: PostgresBrowserPlanStore
    approval_store: PostgresBrowserApprovalStore
    resume_store: PostgresBrowserApprovalResumeStore
    queue: PostgresBrowserJobQueue
    dispatcher: PostgresBrowserOutboxDispatcher
    worker: LeasedBrowserWorker
    executor_router: BrowserExecutorRouter
    worker_service: BrowserWorkerService
    execution_gate: PostgresBrowserExecutionGate
    worker_admission_gate: WorkerAdmissionGate


def create_api_platform(
    *,
    dsn: str,
    identity_resolver: IdentityResolver,
    marketplace_api_dsn: str | None = None,
    connect_timeout: int = 10,
) -> ApiComponents:
    """Build only the authenticated API components using API-side credentials.

    This factory never constructs a queue, dispatcher, browser executor, or
    worker-side database connection. Use it in the public API process.
    """
    if not isinstance(dsn, str) or not dsn.strip():
        raise ValueError("dsn must be a non-empty PostgreSQL connection string")
    marketplace_api_dsn = _optional_dsn("marketplace_api_dsn", marketplace_api_dsn)
    if not callable(identity_resolver):
        raise ValueError("identity_resolver must be a trusted callable")

    run_store = PostgresBrowserRunStore(dsn, connect_timeout=connect_timeout)
    rate_limiter = PostgresBrowserRateLimiter(dsn, connect_timeout=connect_timeout)
    execution_gate = PostgresBrowserExecutionGate(dsn, connect_timeout=connect_timeout)
    plan_store = PostgresBrowserPlanStore(dsn, connect_timeout=connect_timeout)
    approval_store = PostgresBrowserApprovalStore(run_store)
    resume_store = PostgresBrowserApprovalResumeStore(
        run_store, plan_store=plan_store
    )
    registry = PostgresAgentRegistry(
        marketplace_api_dsn or dsn, connect_timeout=connect_timeout
    )

    try:
        from fastapi import FastAPI
    except ImportError as exc:
        raise RuntimeError(
            "Hosted API support requires FastAPI; install agentproof[marketplace-api]"
        ) from exc

    app = FastAPI(title="AgentProof Control Plane", version="0.1.0")
    app.include_router(
        create_browser_router(
            run_store,
            registry,
            identity_resolver,
            approval_store,
            resume_store,
            plan_store=plan_store,
            rate_limiter=rate_limiter,
            execution_enabled=execution_gate.is_enabled,
        )
    )
    app.include_router(create_marketplace_router(registry, identity_resolver))
    return ApiComponents(
        app=app,
        run_store=run_store,
        registry=registry,
        plan_store=plan_store,
        approval_store=approval_store,
        resume_store=resume_store,
        rate_limiter=rate_limiter,
        execution_gate=execution_gate,
    )


def create_oidc_api_platform(
    *,
    dsn: str,
    issuer: str,
    audience: str,
    jwks_url: str,
    membership_store: Any | None = None,
    membership_dsn: str | None = None,
    marketplace_api_dsn: str | None = None,
    jwks_client: Any | None = None,
    connect_timeout: int = 10,
) -> ApiComponents:
    """Build only the OIDC-authenticated public API process components.

    The API process receives the OIDC lookup and API database credentials,
    but no worker database credential, queue, dispatcher, or browser executor.
    """
    membership_dsn = _optional_dsn("membership_dsn", membership_dsn)
    if membership_store is None:
        membership_store = PostgresMembershipStore(
            membership_dsn or dsn, connect_timeout=connect_timeout
        )
    resolver = getattr(membership_store, "resolve_identity", None)
    if not callable(resolver):
        raise ValueError("membership_store must provide resolve_identity")
    authenticator = OIDCAuthenticator(
        issuer=issuer,
        audience=audience,
        jwks_url=jwks_url,
        membership_resolver=resolver,
        jwks_client=jwks_client,
    )
    components = create_api_platform(
        dsn=dsn,
        identity_resolver=authenticator,
        marketplace_api_dsn=marketplace_api_dsn,
        connect_timeout=connect_timeout,
    )
    return replace(
        components,
        oidc_authenticator=authenticator,
        membership_store=membership_store,
    )


def create_worker_platform(
    *,
    dsn: str,
    runtime_context_factory: RuntimeContextFactory,
    tenant_ids: TenantProvider,
    worker_id: str,
    marketplace_worker_dsn: str | None = None,
    connect_timeout: int = 10,
    lease_seconds: int = 90,
    idle_sleep_seconds: float = 1.0,
) -> WorkerComponents:
    """Build only worker-side stores, executors, queue, and dispatcher.

    dsn must point to the same database/schema used by the API process but
    must authenticate as the worker role. No FastAPI app, OIDC membership
    store, or Marketplace publication credential is created here.
    """
    if not isinstance(dsn, str) or not dsn.strip():
        raise ValueError("dsn must be a non-empty PostgreSQL connection string")
    marketplace_worker_dsn = _optional_dsn(
        "marketplace_worker_dsn", marketplace_worker_dsn
    )
    if not callable(runtime_context_factory):
        raise ValueError("runtime_context_factory must be callable")
    if not callable(tenant_ids):
        raise ValueError("tenant_ids must be a trusted server-side callable")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ValueError("worker_id must be a non-empty string")

    run_store = PostgresBrowserRunStore(dsn, connect_timeout=connect_timeout)
    execution_gate = PostgresBrowserExecutionGate(dsn, connect_timeout=connect_timeout)
    plan_store = PostgresBrowserPlanStore(dsn, connect_timeout=connect_timeout)
    approval_store = PostgresBrowserApprovalStore(run_store)
    resume_store = PostgresBrowserApprovalResumeStore(
        run_store, plan_store=plan_store
    )
    registry = PostgresAgentRegistry(
        marketplace_worker_dsn or dsn, connect_timeout=connect_timeout
    )
    queue = PostgresBrowserJobQueue(dsn, connect_timeout=connect_timeout)
    dispatcher = PostgresBrowserOutboxDispatcher(
        dsn, connect_timeout=connect_timeout
    )

    run_executor = TrustedBrowserExecutor(
        run_store, registry, plan_store, runtime_context_factory
    )
    resume_executor = TrustedBrowserResumeExecutor(
        run_store,
        registry,
        plan_store,
        approval_store,
        resume_store,
        runtime_context_factory,
        worker_id=worker_id,
    )
    executor_router = BrowserExecutorRouter(
        run_executor, resume_executor, worker_id=worker_id
    )
    worker = LeasedBrowserWorker(
        queue,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
        heartbeat_interval_seconds=min(5.0, max(1.0, lease_seconds / 3)),
        execution_enabled=execution_gate.is_enabled,
    )
    worker_admission_gate = WorkerAdmissionGate()
    worker_service = BrowserWorkerService(
        worker,
        executor_router,
        dispatcher,
        tenant_ids=tenant_ids,
        idle_sleep_seconds=idle_sleep_seconds,
        admission_gate=worker_admission_gate,
        execution_enabled=execution_gate.is_enabled,
    )
    return WorkerComponents(
        run_store=run_store,
        registry=registry,
        plan_store=plan_store,
        approval_store=approval_store,
        resume_store=resume_store,
        queue=queue,
        dispatcher=dispatcher,
        worker=worker,
        executor_router=executor_router,
        worker_service=worker_service,
        execution_gate=execution_gate,
        worker_admission_gate=worker_admission_gate,
    )
