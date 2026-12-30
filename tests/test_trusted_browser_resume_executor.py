from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agentproof.browser_queue import BrowserJob
from agentproof.browser_runs import BrowserRun, BrowserRunStatus
from agentproof.browser_worker import BrowserStep
from agentproof.manifest import AgentManifest
from agentproof.manifest_policy import ManifestBoundAgentProof
from agentproof.models import Principal
from agentproof.policy import Policy, PolicyRule, RuleEffect, policy_revision_digest
from agentproof.registry import PublishedAgent
from agentproof.resume_cursor import TrustedResumeCursor, canonical_plan_digest, compute_resume_cursor_digest
from agentproof.trusted_browser_resume_executor import TrustedBrowserResumeExecutor


def _manifest() -> AgentManifest:
    return AgentManifest.from_dict({
        "schema_version": 1, "slug": "read-only-helper", "name": "Read only helper",
        "version": "1.0.0", "description": "test", "publisher_id": "publisher_a",
        "runtime": "python3.12", "entrypoint": "agent.main:run",
        "permissions": {"actions": ["browser.navigate", "browser.read"],
                        "domains": ["example.com"], "data_access": []},
    })


def _run() -> BrowserRun:
    return BrowserRun(
        run_id="run-1", tenant_id="tenant-a", created_by="user-a",
        agent_slug="read-only-helper", agent_version="1.0.0",
        status=BrowserRunStatus.QUEUED, created_at=datetime.now(UTC).isoformat(),
        updated_at=datetime.now(UTC).isoformat(), max_actions=10,
        max_duration_seconds=60, max_page_chars=1000, actions_used=1,
        cancel_requested=False, error=None,
    )


def _job(kind: str = "resume") -> BrowserJob:
    return BrowserJob(
        job_id="job-resume", tenant_id="tenant-a", run_id="run-1",
        status="leased", attempts=1, max_attempts=3,
        available_at=datetime.now(UTC), lease_owner="worker-a",
        lease_token="lease-token", lease_expires_at=datetime.now(UTC),
        last_error=None, job_kind=kind, attempt_id="attempt-1" if kind == "resume" else None,
    )


class _Runs:
    def __init__(self) -> None:
        self.run = _run()
        self.transitions = []
        self.checkpoints = []

    def get_run(self, tenant_id, run_id):
        return self.run

    def pause_for_approval(self, tenant_id, run_id, payload):
        self.checkpoints.append(payload)
        self.run = replace(self.run, status=BrowserRunStatus.AWAITING_APPROVAL)
        return self.run

    def transition(self, tenant_id, run_id, target, *, error=None):
        self.transitions.append(target)
        self.run = replace(self.run, status=target, error=error)
        return self.run


class _Registry:
    def __init__(self, *, consent=True):
        self.manifest = _manifest()
        self.published = PublishedAgent(
            slug=self.manifest.slug, version=self.manifest.version,
            publisher_id=self.manifest.publisher_id,
            manifest_json=self.manifest.canonical_json(),
            manifest_digest=self.manifest.content_digest(),
            artifact_digest="a" * 64, artifact_size=12,
            published_at=datetime.now(UTC).isoformat(),
        )
        self.consent = consent

    def get(self, slug, version):
        return self.published

    def has_installation_consent(self, tenant_id, slug, version, manifest_digest):
        return self.consent


class _State:
    def __init__(self, attempt, cursor, run_store):
        self.attempt = attempt
        self.cursor = cursor
        self.run_store = run_store
        self.claimed = False
        self.grants = []
        self.finished = []

    def get(self, tenant_id, attempt_id):
        if tenant_id != self.attempt.tenant_id or attempt_id != self.attempt.attempt_id:
            return None
        return self.attempt

    def claim_for_lease(self, tenant_id, attempt_id, job_id, worker_id, lease_token):
        self.claimed = True
        return self.attempt

    def assert_active_lease(self, *args):
        return True

    def load_cursor(self, tenant_id, attempt_id):
        return self.cursor

    def derive_and_persist_cursor(self, *args, **kwargs):
        raise AssertionError("existing durable cursor should be loaded")

    def consume_execution_grant(self, authorization, **kwargs):
        self.grants.append((authorization, kwargs))
        return SimpleNamespace(
            tenant_id="tenant-a", attempt_id="attempt-1", run_id="run-1",
            step_index=0, action="browser.navigate", resource="example.com",
            approval_digest=authorization.approval_digest,
            checkpoint_digest="c" * 64, lease_owner="worker-a",
            lease_token="lease-token", consumed_at=datetime.now(UTC),
        )

    def finish_attempt(self, tenant_id, attempt_id, **kwargs):
        self.finished.append(kwargs)
        target = {
            "succeeded": BrowserRunStatus.SUCCEEDED,
            "failed": BrowserRunStatus.FAILED,
            "cancelled": BrowserRunStatus.CANCELLED,
            "paused": BrowserRunStatus.AWAITING_APPROVAL,
        }[kwargs["outcome"]]
        self.run_store.run = replace(self.run_store.run, status=target)
        return self.run_store.run


class _Approvals:
    def __init__(self, approval, runs, resume_state=None):
        self.approval = approval
        self.runs = runs
        self.resume_state = resume_state
        self.requests = []

    def get(self, tenant_id, approval_id):
        return self.approval

    def pause_and_request(self, tenant_id, run_id, requested_by, **kwargs):
        self.requests.append((tenant_id, run_id, requested_by, kwargs))
        self.runs.checkpoints.append({
            "index": kwargs["step_index"],
            "action": kwargs["action"],
            "resource": kwargs["resource"],
            "plan_digest": kwargs["plan_digest"],
            "manifest_digest": kwargs["manifest_digest"],
            "policy_revision": kwargs["policy_revision"],
        })
        self.runs.run = replace(
            self.runs.run, status=BrowserRunStatus.AWAITING_APPROVAL
        )
        if kwargs.get("resume_store") is not None and self.resume_state is not None:
            # Mirror the atomic database transition: pause the attempt and
            # clear its active lease in the same approval checkpoint operation.
            self.resume_state.attempt.status = "paused"
        return SimpleNamespace(approval_id="renewed-approval")


class _Runtime:
    def __init__(self, manifest, policy, *, fail=False):
        self.tenant_id = "tenant-a"
        self.run_id = "run-1"
        self.engine = ManifestBoundAgentProof(policy, manifest)
        self.principal = Principal("user-a")
        self.started = False
        self.executed = []
        self.fail = fail

    async def start(self):
        self.started = True

    async def execute_resume_instruction(self, authorization, **kwargs):
        self.executed.append((authorization, kwargs))
        if self.fail:
            raise RuntimeError("simulated browser failure")


def _build(*, consent=True, fail=False, renewal=False):
    runs = _Runs()
    manifest = _manifest()
    steps = (
        (BrowserStep("navigate", "https://example.com"), BrowserStep("read_page"))
        if renewal else (BrowserStep("navigate", "https://example.com"),)
    )
    plan_digest = canonical_plan_digest(steps)
    rules = [PolicyRule(
        id="approval", effect=RuleEffect.REQUIRE_APPROVAL,
        action="browser.navigate", resource="example.com",
    )]
    if renewal:
        rules.append(PolicyRule(
            id="renewal", effect=RuleEffect.REQUIRE_APPROVAL,
            action="browser.read", resource="example.com",
        ))
    policy = Policy(rules=tuple(rules))
    revision = policy_revision_digest(policy)
    attempt = SimpleNamespace(
        tenant_id="tenant-a", attempt_id="attempt-1", approval_id="approval-1",
        run_id="run-1", request_digest="b" * 64, step_index=0,
        action="browser.navigate", resource="example.com",
        plan_digest=plan_digest, manifest_digest=manifest.content_digest(),
        policy_revision=revision, status="claimed", resumed_by="admin-a",
    )
    checkpoint = compute_resume_cursor_digest(
        tenant_id="tenant-a", run_id="run-1", attempt_id="attempt-1",
        step_index=0, action="browser.navigate", resource="example.com",
        plan_digest=plan_digest, manifest_digest=manifest.content_digest(),
        policy_revision=revision,
    )
    cursor = TrustedResumeCursor(
        tenant_id="tenant-a", run_id="run-1", attempt_id="attempt-1",
        step_index=0, action="browser.navigate", resource="example.com",
        bootstrap_url=None, plan_digest=plan_digest,
        manifest_digest=manifest.content_digest(), policy_revision=revision,
        checkpoint_digest=checkpoint,
    )
    approval = SimpleNamespace(
        approval_id="approval-1", tenant_id="tenant-a", run_id="run-1",
        requested_by="user-a", decided_by="admin-a", status="approved",
        step_index=0, action="browser.navigate", resource="example.com",
        request_digest="b" * 64, plan_digest=plan_digest,
        manifest_digest=manifest.content_digest(), policy_revision=revision,
    )
    plan = SimpleNamespace(
        tenant_id="tenant-a", run_id="run-1", created_by="user-a",
        plan_digest=plan_digest, manifest_digest=manifest.content_digest(),
        steps=steps,
    )
    runtime = _Runtime(manifest, policy, fail=fail)

    @asynccontextmanager
    async def factory(_job, _run, _manifest):
        yield runtime

    class Plans:
        def load_plan(self, tenant_id, run_id):
            return plan

    state = _State(attempt, cursor, runs)
    approvals = _Approvals(approval, runs, state)
    executor = TrustedBrowserResumeExecutor(
        runs, _Registry(consent=consent), Plans(), approvals,
        state, factory, worker_id="worker-a",
    )
    return executor, state, runtime, runs, approvals


def test_resume_executor_rejects_normal_job_before_claiming_attempt():
    executor, state, _, _, _ = _build()
    with pytest.raises(ValueError, match="attempt-bound resume"):
        asyncio.run(executor(_job("run")))
    assert not state.claimed


def test_resume_executor_ack_retry_after_atomic_pause_does_not_replay_attempt():
    executor, state, runtime, runs, approvals = _build(renewal=True)
    state.attempt.status = "paused"
    runs.run = replace(runs.run, status=BrowserRunStatus.AWAITING_APPROVAL)

    asyncio.run(executor(_job()))

    assert not state.claimed
    assert runtime.started is False
    assert runtime.executed == []
    assert approvals.requests == []


def test_paused_resume_replay_rejects_mismatched_attempt_identity():
    executor, state, runtime, runs, _ = _build()
    state.attempt.status = "paused"
    state.attempt.run_id = "another-run"
    runs.run = replace(runs.run, status=BrowserRunStatus.AWAITING_APPROVAL)

    with pytest.raises(PermissionError, match="queue identity"):
        asyncio.run(executor(_job()))

    assert not state.claimed
    assert runtime.started is False


def test_paused_resume_replay_requires_approval_waiting_run():
    executor, state, runtime, runs, _ = _build()
    state.attempt.status = "paused"

    with pytest.raises(PermissionError, match="approval-waiting run"):
        asyncio.run(executor(_job()))

    assert not state.claimed
    assert runtime.started is False


def test_resume_executor_runs_approved_instruction_with_one_time_grant():
    executor, state, runtime, runs, _ = _build()
    asyncio.run(executor(_job()))
    assert state.claimed
    assert runtime.started
    assert len(runtime.executed) == 1
    assert len(state.grants) == 1
    assert state.finished[0]["outcome"] == "succeeded"
    assert runs.run.status is BrowserRunStatus.SUCCEEDED
    assert runs.transitions == [BrowserRunStatus.RUNNING]


def test_resume_executor_finalizes_preflight_failure_while_run_is_queued():
    executor, state, runtime, runs, _ = _build(consent=False)
    with pytest.raises(PermissionError, match="has not consented"):
        asyncio.run(executor(_job()))
    assert not runtime.started
    assert state.finished[0]["outcome"] == "failed"
    assert runs.run.status is BrowserRunStatus.FAILED


def test_resume_executor_fails_run_when_browser_action_fails_after_grant():
    executor, state, runtime, runs, _ = _build(fail=True)
    with pytest.raises(RuntimeError, match="simulated browser failure"):
        asyncio.run(executor(_job()))
    assert len(state.grants) == 1
    assert state.finished[0]["outcome"] == "failed"
    assert runs.run.status is BrowserRunStatus.FAILED



def test_later_continuation_requiring_approval_pauses_and_creates_new_request():
    executor, state, runtime, runs, approvals = _build(renewal=True)

    asyncio.run(executor(_job()))

    assert runs.run.status is BrowserRunStatus.AWAITING_APPROVAL
    assert len(runs.checkpoints) == 1
    checkpoint = runs.checkpoints[0]
    assert checkpoint["index"] == 1
    assert checkpoint["action"] == "browser.read"
    assert checkpoint["resource"] == "example.com"
    assert len(approvals.requests) == 1
    tenant_id, run_id, requested_by, request = approvals.requests[0]
    assert (tenant_id, run_id, requested_by) == ("tenant-a", "run-1", "user-a")
    expected_request = {
        "step_index": 1,
        "action": "browser.read",
        "resource": "example.com",
        "plan_digest": checkpoint["plan_digest"],
        "manifest_digest": checkpoint["manifest_digest"],
        "policy_revision": checkpoint["policy_revision"],
    }
    assert {key: request[key] for key in expected_request} == expected_request
    assert request["resume_store"] is state
    assert request["attempt_id"] == "attempt-1"
    assert request["job_id"] == "job-resume"
    assert request["worker_id"] == "worker-a"
    assert request["lease_token"] == "lease-token"
    assert state.attempt.status == "paused"
    assert state.finished == []  # pause + attempt release committed atomically
    # The previously approved navigate checkpoint must execute exactly once;
    # only the newly gated read continuation is paused for renewed approval.
    assert len(runtime.executed) == 1
    assert runtime.executed[0][0].instruction.purpose == "approved_action"
    assert runtime.executed[0][0].instruction.step_index == 0
