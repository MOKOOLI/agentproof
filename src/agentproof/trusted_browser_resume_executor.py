"""Lease-fenced executor for approved browser-plan continuations.

The executor composes authoritative PostgreSQL stores, the immutable resume
blueprint, fresh manifest-bound policy decisions, one-time execution grants,
and a fresh isolated browser context. Later continuation steps that require
human approval are durably paused and receive a new checkpoint-bound request.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol

from agentproof.approval_gate import ApprovalBinding
from agentproof.browser_queue import BrowserJob
from agentproof.browser_runs import BrowserRun, BrowserRunStatus
from agentproof.manifest import AgentManifest
from agentproof.manifest_policy import ManifestBoundAgentProof
from agentproof.models import DecisionStatus, Principal
from agentproof.policy import policy_revision_digest
from agentproof.registry import PublishedAgent
from agentproof.resume_authorization import authorize_resume_instruction
from agentproof.resume_plan import build_resume_instructions


class ResumeRunStore(Protocol):
    def get_run(self, tenant_id: str, run_id: str) -> BrowserRun | None: ...
    def transition(
        self, tenant_id: str, run_id: str, target: BrowserRunStatus, *,
        error: str | None = None,
    ) -> BrowserRun: ...
    def pause_for_approval(
        self, tenant_id: str, run_id: str, payload: dict[str, Any]
    ) -> BrowserRun: ...


class ResumeRegistry(Protocol):
    def get(self, slug: str, version: str) -> PublishedAgent | None: ...
    def has_installation_consent(
        self, tenant_id: str, slug: str, version: str, manifest_digest: str
    ) -> bool: ...


class ResumePlanStore(Protocol):
    def load_plan(self, tenant_id: str, run_id: str) -> Any: ...


class ResumeApprovalStore(Protocol):
    def get(self, tenant_id: str, approval_id: str) -> Any | None: ...
    def pause_and_request(
        self, tenant_id: str, run_id: str, requested_by: str, *,
        step_index: int, action: str, resource: str,
        plan_digest: str, manifest_digest: str, policy_revision: str,
        resume_store: Any | None = None,
        attempt_id: str | None = None,
        job_id: str | None = None,
        worker_id: str | None = None,
        lease_token: str | None = None,
    ) -> Any: ...


class ResumeStateStore(Protocol):
    def get(self, tenant_id: str, attempt_id: str) -> Any | None: ...
    def claim_for_lease(
        self, tenant_id: str, attempt_id: str, job_id: str,
        worker_id: str, lease_token: str,
    ) -> Any: ...
    def assert_active_lease(
        self, tenant_id: str, attempt_id: str, job_id: str,
        worker_id: str, lease_token: str,
    ) -> bool: ...
    def derive_and_persist_cursor(
        self, tenant_id: str, attempt_id: str, *, job_id: str,
        worker_id: str, lease_token: str,
    ) -> Any: ...
    def load_cursor(self, tenant_id: str, attempt_id: str) -> Any | None: ...
    def consume_execution_grant(
        self, authorization: Any, *, job_id: str, worker_id: str,
        lease_token: str,
    ) -> Any: ...
    def finish_attempt(
        self, tenant_id: str, attempt_id: str, *, job_id: str,
        worker_id: str, lease_token: str, outcome: str,
        error_code: str | None = None,
    ) -> Any: ...


ResumeRuntimeFactory = Callable[
    [BrowserJob, BrowserRun, AgentManifest],
    AbstractAsyncContextManager[Any],
]


class TrustedBrowserResumeExecutor:
    """Execute one approved continuation without replaying completed steps."""

    def __init__(
        self,
        run_store: ResumeRunStore,
        registry: ResumeRegistry,
        plan_store: ResumePlanStore,
        approval_store: ResumeApprovalStore,
        resume_store: ResumeStateStore,
        runtime_context_factory: ResumeRuntimeFactory,
        *,
        worker_id: str,
    ) -> None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string")
        self.run_store = run_store
        self.registry = registry
        self.plan_store = plan_store
        self.approval_store = approval_store
        self.resume_store = resume_store
        self.runtime_context_factory = runtime_context_factory
        self.worker_id = worker_id

    async def __call__(self, job: BrowserJob) -> None:
        if (
            job.job_kind != "resume"
            or not isinstance(job.attempt_id, str)
            or not job.attempt_id.strip()
        ):
            raise ValueError("resume executor accepts only attempt-bound resume jobs")
        if (
            job.status != "leased"
            or job.lease_owner != self.worker_id
            or not isinstance(job.lease_token, str)
            or not job.lease_token.strip()
        ):
            raise PermissionError("resume job is not held by this worker's active lease")

        tenant_id, run_id, attempt_id = job.tenant_id, job.run_id, job.attempt_id
        token = job.lease_token
        existing_attempt = self.resume_store.get(tenant_id, attempt_id)
        if existing_attempt is not None and existing_attempt.status == "paused":
            if (
                existing_attempt.tenant_id != tenant_id
                or existing_attempt.attempt_id != attempt_id
                or existing_attempt.run_id != run_id
                or not isinstance(existing_attempt.approval_id, str)
                or not existing_attempt.approval_id.strip()
            ):
                raise PermissionError("paused resume attempt does not match the queue identity")
            paused_run = self.run_store.get_run(tenant_id, run_id)
            if (
                paused_run is None
                or paused_run.tenant_id != tenant_id
                or paused_run.run_id != run_id
                or paused_run.status is not BrowserRunStatus.AWAITING_APPROVAL
            ):
                raise PermissionError("paused resume attempt has no matching approval-waiting run")
            # A crash may occur after the atomic pause transaction but before
            # queue acknowledgement. Do not reclaim or replay the paused attempt.
            return
        attempt = self.resume_store.claim_for_lease(
            tenant_id, attempt_id, job.job_id, self.worker_id, token
        )
        paused_for_approval = False
        try:
            if attempt.run_id != run_id or attempt.tenant_id != tenant_id:
                raise PermissionError("resume attempt does not match the queue reference")
            run = self.run_store.get_run(tenant_id, run_id)
            if run is None:
                raise LookupError("authoritative browser run not found")
            if (
                run.tenant_id != tenant_id
                or run.run_id != run_id
                or run.status is not BrowserRunStatus.QUEUED
                or run.cancel_requested
            ):
                raise PermissionError("resume run is not queued for this requester and attempt")

            published = self.registry.get(run.agent_slug, run.agent_version)
            if published is None:
                raise LookupError("pinned marketplace agent version not found")
            if published.slug != run.agent_slug or published.version != run.agent_version:
                raise PermissionError("registry returned a different pinned agent version")
            manifest = AgentManifest.from_dict(json.loads(published.manifest_json))
            if (
                manifest.slug != run.agent_slug
                or manifest.version != run.agent_version
                or manifest.publisher_id != published.publisher_id
                or manifest.content_digest() != published.manifest_digest
                or published.manifest_digest != attempt.manifest_digest
            ):
                raise PermissionError("pinned manifest identity or digest mismatch")
            if not self.registry.has_installation_consent(
                tenant_id, run.agent_slug, run.agent_version, published.manifest_digest
            ):
                raise PermissionError("tenant has not consented to this exact agent version")

            plan = self.plan_store.load_plan(tenant_id, run_id)
            if (
                plan.tenant_id != tenant_id
                or plan.run_id != run_id
                or plan.created_by != run.created_by
                or plan.plan_digest != attempt.plan_digest
                or plan.manifest_digest != published.manifest_digest
            ):
                raise PermissionError("authoritative immutable plan does not match the approved attempt")

            self.resume_store.assert_active_lease(
                tenant_id, attempt_id, job.job_id, self.worker_id, token
            )
            cursor = self.resume_store.load_cursor(tenant_id, attempt_id)
            if cursor is None:
                cursor = self.resume_store.derive_and_persist_cursor(
                    tenant_id, attempt_id, job_id=job.job_id,
                    worker_id=self.worker_id, lease_token=token,
                )
            resume_plan = build_resume_instructions(
                plan=plan, cursor=cursor, tenant_id=tenant_id,
                run_id=run_id, attempt_id=attempt_id,
            )
            approval = self.approval_store.get(tenant_id, attempt.approval_id)
            if approval is None:
                raise LookupError("authoritative approval decision not found")
            if (
                approval.status != "approved"
                or approval.tenant_id != tenant_id
                or approval.run_id != run_id
                or approval.requested_by != run.created_by
                or not approval.decided_by
                or approval.decided_by == approval.requested_by
                or approval.step_index != attempt.step_index
                or approval.action != attempt.action
                or approval.resource != attempt.resource
                or approval.request_digest != attempt.request_digest
                or not isinstance(approval.plan_digest, str)
                or not isinstance(approval.manifest_digest, str)
                or not isinstance(approval.policy_revision, str)
                or approval.plan_digest != attempt.plan_digest
                or approval.manifest_digest != attempt.manifest_digest
                or approval.policy_revision != attempt.policy_revision
            ):
                raise PermissionError("approval decision does not match the immutable resume attempt")
            binding = ApprovalBinding(
                tenant_id=approval.tenant_id,
                run_id=approval.run_id,
                attempt_id=attempt_id,
                requested_by=approval.requested_by,
                decided_by=approval.decided_by,
                status=approval.status,
                step_index=approval.step_index,
                action=approval.action,
                resource=approval.resource,
                plan_digest=approval.plan_digest,
                manifest_digest=approval.manifest_digest,
                policy_revision=approval.policy_revision,
            )


            async with self.runtime_context_factory(job, run, manifest) as runtime:
                if (
                    runtime.tenant_id != tenant_id
                    or runtime.run_id != run_id
                    or not isinstance(runtime.engine, ManifestBoundAgentProof)
                    or runtime.engine.manifest_digest != published.manifest_digest
                    or runtime.engine.manifest_slug != run.agent_slug
                    or runtime.engine.manifest_version != run.agent_version
                    or not isinstance(runtime.principal, Principal)
                    or runtime.principal.id != run.created_by
                ):
                    raise PermissionError("fresh runtime identity or manifest permission ceiling mismatch")
                await runtime.start()
                self.resume_store.assert_active_lease(
                    tenant_id, attempt_id, job.job_id, self.worker_id, token
                )
                current = self.run_store.get_run(tenant_id, run_id)
                if current is None or current.cancel_requested or current.status is not BrowserRunStatus.QUEUED:
                    raise RuntimeError("resume run was cancelled or changed before execution")
                self.run_store.transition(tenant_id, run_id, BrowserRunStatus.RUNNING)

                for instruction in resume_plan.instructions:
                    self.resume_store.assert_active_lease(
                        tenant_id, attempt_id, job.job_id, self.worker_id, token
                    )
                    current = self.run_store.get_run(tenant_id, run_id)
                    if current is None or current.cancel_requested or current.status is not BrowserRunStatus.RUNNING:
                        raise RuntimeError("resume run is no longer active")
                    policy_revision = policy_revision_digest(runtime.engine.policy)
                    authorization = authorize_resume_instruction(
                        resume_plan=resume_plan,
                        instruction=instruction,
                        engine=runtime.engine,
                        agent_id=run.agent_slug,
                        principal=runtime.principal,
                        requester_id=run.created_by,
                        current_policy_revision=policy_revision,
                        approval_binding=binding if instruction.purpose == "approved_action" else None,
                    )
                    if (
                        authorization.decision.status is DecisionStatus.REQUIRE_APPROVAL
                        and instruction.purpose == "continuation"
                    ):
                        action_id = (
                            "browser.navigate"
                            if instruction.action == "navigate"
                            else "browser.read"
                        )
                        self.approval_store.pause_and_request(
                            tenant_id,
                            run_id,
                            run.created_by,
                            step_index=instruction.step_index,
                            action=action_id,
                            resource=instruction.resource,
                            plan_digest=resume_plan.plan_digest,
                            manifest_digest=resume_plan.manifest_digest,
                            policy_revision=authorization.policy_revision,
                            resume_store=self.resume_store,
                            attempt_id=attempt_id,
                            job_id=job.job_id,
                            worker_id=self.worker_id,
                            lease_token=token,
                        )
                        paused_for_approval = True
                        break
                    grant = None
                    if instruction.purpose == "approved_action":
                        if authorization.approval is None:
                            raise PermissionError("approved checkpoint did not produce action-bound approval evidence")
                        grant = self.resume_store.consume_execution_grant(
                            authorization.approval,
                            job_id=job.job_id,
                            worker_id=self.worker_id,
                            lease_token=token,
                        )
                    await runtime.execute_resume_instruction(
                        authorization,
                        expected_lease_owner=self.worker_id,
                        expected_lease_token=token,
                        execution_grant=grant,
                        lease_guard=lambda: self.resume_store.assert_active_lease(
                            tenant_id, attempt_id, job.job_id, self.worker_id, token
                        ),
                    )

                if not paused_for_approval:
                    self.resume_store.assert_active_lease(
                        tenant_id, attempt_id, job.job_id, self.worker_id, token
                    )
                    current = self.run_store.get_run(tenant_id, run_id)
                    if current is None or current.cancel_requested:
                        raise RuntimeError("resume run was cancelled before finalization")

            if not paused_for_approval:
                self.resume_store.finish_attempt(
                    tenant_id, attempt_id, job_id=job.job_id,
                    worker_id=self.worker_id, lease_token=token,
                    outcome="succeeded",
                )
        except asyncio.CancelledError:
            current = self.run_store.get_run(tenant_id, run_id)
            if current is not None and current.status in {
                BrowserRunStatus.QUEUED, BrowserRunStatus.RUNNING
            }:
                outcome = "cancelled" if current.cancel_requested else "failed"
                try:
                    self.resume_store.finish_attempt(
                        tenant_id, attempt_id, job_id=job.job_id,
                        worker_id=self.worker_id, lease_token=token,
                        outcome=outcome,
                        error_code=None if outcome == "cancelled" else "worker_interrupted",
                    )
                except Exception:
                    # A lost/expired lease prevents stale workers from mutating
                    # authoritative run state. Queue reaping remains terminal.
                    pass
            raise
        except Exception as exc:
            current = self.run_store.get_run(tenant_id, run_id)
            if current is not None and current.status in {
                BrowserRunStatus.QUEUED, BrowserRunStatus.RUNNING
            }:
                outcome = "cancelled" if current.cancel_requested else "failed"
                self.resume_store.finish_attempt(
                    tenant_id, attempt_id, job_id=job.job_id,
                    worker_id=self.worker_id, lease_token=token,
                    outcome=outcome, error_code=type(exc).__name__,
                )
            raise
