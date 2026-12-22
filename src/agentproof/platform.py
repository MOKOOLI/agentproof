"""Explicit composition root for the AgentProof hosted control plane.

This module wires already-configured PostgreSQL stores, trusted identity
resolution, isolated runtime factories, queue dispatch, and both executor
paths. It intentionally does not invent an identity provider, run migrations,
or claim that a container runtime/network firewall has been provisioned.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agentproof.browser_api import create_browser_router
from agentproof.browser_executor_router import BrowserExecutorRouter
from agentproof.browser_outbox import PostgresBrowserOutboxDispatcher
from agentproof.browser_queue import PostgresBrowserJobQueue
from agentproof.browser_worker_service import BrowserWorkerService, TenantProvider
from agentproof.distributed_worker import LeasedBrowserWorker
from agentproof.marketplace_api import IdentityResolver, create_marketplace_router
from agentproof.postgres_browser_approvals import PostgresBrowserApprovalStore
from agentproof.postgres_browser_plans import PostgresBrowserPlanStore
from agentproof.postgres_browser_resume import PostgresBrowserApprovalResumeStore
from agentproof.postgres_browser_runs import PostgresBrowserRunStore
from agentproof.postgres_registry import PostgresAgentRegistry
from agentproof.trusted_browser_executor import RuntimeContextFactory, TrustedBrowserExecutor
from agentproof.trusted_browser_resume_executor import TrustedBrowserResumeExecutor


@dataclass(frozen=True, slots=True)
class PlatformComponents:
    """Fully wired application and worker components for one deployment."""

    app: Any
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
) -> PlatformComponents:
    """Build the PostgreSQL-backed FastAPI app and its matching worker.

    The caller must provide a resolver that verifies real sessions/tokens and
    tenant membership, plus a runtime factory that creates a fresh isolated
    browser context and a manifest-bound policy engine for every invocation.
    SQL migrations must already have been applied by the deployment pipeline.
    """
    if not isinstance(dsn, str) or not dsn.strip():
        raise ValueError("dsn must be a non-empty PostgreSQL connection string")
    if not callable(identity_resolver):
        raise ValueError("identity_resolver must be a trusted callable")
    if not callable(runtime_context_factory):
        raise ValueError("runtime_context_factory must be callable")
    if not callable(tenant_ids):
        raise ValueError("tenant_ids must be a trusted server-side callable")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ValueError("worker_id must be a non-empty string")

    run_store = PostgresBrowserRunStore(dsn, connect_timeout=connect_timeout)
    registry = PostgresAgentRegistry(dsn, connect_timeout=connect_timeout)
    plan_store = PostgresBrowserPlanStore(dsn, connect_timeout=connect_timeout)
    approval_store = PostgresBrowserApprovalStore(run_store)
    resume_store = PostgresBrowserApprovalResumeStore(
        run_store, plan_store=plan_store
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
        queue, worker_id=worker_id, lease_seconds=lease_seconds
    )
    worker_service = BrowserWorkerService(
        worker,
        executor_router,
        dispatcher,
        tenant_ids=tenant_ids,
        idle_sleep_seconds=idle_sleep_seconds,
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
            run_store, registry, identity_resolver, approval_store, resume_store
        )
    )
    app.include_router(create_marketplace_router(registry, identity_resolver))

    return PlatformComponents(
        app=app,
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
    )
