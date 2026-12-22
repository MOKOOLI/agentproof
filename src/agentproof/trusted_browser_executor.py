"""Trusted composition boundary between queue jobs and browser execution.

This adapter treats queue rows as references only. It reloads authoritative run,
manifest, consent and plan data before constructing a per-run runtime context.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from agentproof.browser_runs import BrowserRun, BrowserRunStatus
from agentproof.browser_worker import BrowserStep, BrowserWorker
from agentproof.browser_queue import BrowserJob
from agentproof.manifest import AgentManifest
from agentproof.registry import PublishedAgent
from agentproof.browser_runtime import PolicyGatedBrowserRuntime
from agentproof.manifest_policy import ManifestBoundAgentProof


class TrustedRunStore(Protocol):
    def get_run(self, tenant_id: str, run_id: str) -> BrowserRun | None: ...
    def append_event(self, tenant_id: str, run_id: str, event_type: str, payload: dict[str, object]) -> object: ...


class TrustedRegistry(Protocol):
    def get(self, slug: str, version: str) -> PublishedAgent | None: ...
    def has_installation_consent(
        self, tenant_id: str, slug: str, version: str, manifest_digest: str
    ) -> bool: ...


class TrustedPlan(Protocol):
    @property
    def manifest_digest(self) -> str: ...
    @property
    def plan_digest(self) -> str: ...
    @property
    def steps(self) -> tuple[BrowserStep, ...]: ...


class TrustedPlanStore(Protocol):
    def load_plan(self, tenant_id: str, run_id: str) -> TrustedPlan: ...


RuntimeContextFactory = Callable[
    [BrowserJob, BrowserRun, AgentManifest],
    AbstractAsyncContextManager[PolicyGatedBrowserRuntime],
]


class TrustedBrowserExecutor:
    """Validate every trust boundary before a browser runtime can be created.

    The plan store must be server-controlled and tenant scoped. This class never
    executes package code. Marketplace artifacts remain inert data until a
    separate, isolated agent-runtime design is implemented.
    """

    def __init__(
        self,
        run_store: TrustedRunStore,
        registry: TrustedRegistry,
        plan_store: TrustedPlanStore,
        runtime_context_factory: RuntimeContextFactory,
    ) -> None:
        self.run_store = run_store
        self.registry = registry
        self.plan_store = plan_store
        self.runtime_context_factory = runtime_context_factory

    async def __call__(self, job: BrowserJob) -> None:
        # Resume jobs carry a distinct approval-attempt identity and must never
        # fall through the normal executor, which starts plans at step zero.
        if job.job_kind != "run" or job.attempt_id is not None:
            raise ValueError("resume jobs require the dedicated resume-aware executor")
        run = self.run_store.get_run(job.tenant_id, job.run_id)
        if run is None:
            raise LookupError("browser run not found")
        if run.tenant_id != job.tenant_id or run.run_id != job.run_id:
            raise PermissionError("queue reference does not match authoritative run")
        if run.status is BrowserRunStatus.CANCELLED or run.cancel_requested:
            self.run_store.append_event(
                job.tenant_id, job.run_id, "worker.skipped_cancelled", {}
            )
            return
        if run.status is not BrowserRunStatus.QUEUED:
            raise ValueError("browser run is not queued")

        published = self.registry.get(run.agent_slug, run.agent_version)
        if published is None:
            raise LookupError("pinned marketplace agent version not found")
        if (
            published.slug != run.agent_slug
            or published.version != run.agent_version
        ):
            raise PermissionError("registry returned a different agent version")

        try:
            manifest_data = json.loads(published.manifest_json)
        except (TypeError, ValueError) as exc:
            raise ValueError("stored marketplace manifest is invalid") from exc
        manifest = AgentManifest.from_dict(manifest_data)
        if (
            manifest.slug != run.agent_slug
            or manifest.version != run.agent_version
            or manifest.publisher_id != published.publisher_id
            or manifest.content_digest() != published.manifest_digest
        ):
            raise PermissionError("pinned manifest identity or digest mismatch")

        if not self.registry.has_installation_consent(
            job.tenant_id,
            run.agent_slug,
            run.agent_version,
            published.manifest_digest,
        ):
            raise PermissionError("tenant has not consented to this exact agent version")

        plan = self.plan_store.load_plan(job.tenant_id, job.run_id)
        if plan.manifest_digest != published.manifest_digest:
            raise PermissionError("browser plan is bound to a different manifest digest")
        if (
            not isinstance(plan.plan_digest, str)
            or len(plan.plan_digest) != 64
            or any(char not in "0123456789abcdef" for char in plan.plan_digest)
        ):
            raise PermissionError("browser plan digest is missing or malformed")
        steps = plan.steps
        if not isinstance(steps, tuple) or not steps:
            raise ValueError("trusted browser plan is missing or malformed")
        if len(steps) > 100 or any(not isinstance(step, BrowserStep) for step in steps):
            raise ValueError("trusted browser plan exceeds limits or contains invalid steps")

        # Factory contract: a fresh isolated context per invocation, with a
        # policy engine built from the pinned manifest's declared permissions.
        async with self.runtime_context_factory(job, run, manifest) as runtime:
            if runtime.tenant_id != job.tenant_id or runtime.run_id != job.run_id:
                raise PermissionError("runtime factory returned a mismatched run identity")
            if not isinstance(runtime.engine, ManifestBoundAgentProof):
                raise PermissionError("runtime policy must enforce the pinned manifest permission ceiling")
            if (
                runtime.engine.manifest_digest != published.manifest_digest
                or runtime.engine.manifest_slug != run.agent_slug
                or runtime.engine.manifest_version != run.agent_version
            ):
                raise PermissionError("runtime policy is not bound to the pinned agent manifest")
            worker = BrowserWorker(
                self.run_store,  # type: ignore[arg-type]
                runtime,
                tenant_id=job.tenant_id,
                run_id=job.run_id,
            )
            result = await worker.execute(
                steps,
                plan_digest=plan.plan_digest,
                manifest_digest=published.manifest_digest,
            )
            self.run_store.append_event(
                job.tenant_id,
                job.run_id,
                "worker.execution_result",
                {"status": result.status.value, "agent_slug": run.agent_slug,
                 "agent_version": run.agent_version},
            )
