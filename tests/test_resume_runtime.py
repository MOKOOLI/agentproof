from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import replace
from datetime import UTC, datetime
from functools import wraps
from typing import Any
from types import SimpleNamespace

import pytest

from agentproof.approval_gate import ApprovalAuthorization
from agentproof.browser_runtime import PolicyGatedBrowserRuntime
from agentproof.manifest import AgentManifest
from agentproof.manifest_policy import ManifestBoundAgentProof
from agentproof.models import Decision, DecisionStatus, Principal
from agentproof.policy import Policy, PolicyRule, RuleEffect, policy_revision_digest
from agentproof.postgres_browser_resume import ConsumedBrowserExecutionGrant
from agentproof.resume_authorization import ResumeInstructionAuthorization
from agentproof.resume_plan import ResumeInstruction


def async_test(
    function: Callable[..., Coroutine[Any, Any, None]],
) -> Callable[..., None]:
    @wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> None:
        asyncio.run(function(*args, **kwargs))

    return wrapper


class FakeBody:
    async def inner_text(self, *, timeout: int | None = None) -> str:
        assert timeout is not None
        return "visible page content"


class FakePage:
    def __init__(self) -> None:
        self.url = "https://example.com/context"
        self.guard_installed = False
        self.goto_calls: list[str] = []

    async def route(self, pattern, handler) -> None:
        assert pattern == "**/*"
        self.guard_installed = True

    async def goto(self, url: str, *, wait_until: str, timeout: int):
        assert wait_until == "domcontentloaded"
        assert timeout > 0
        self.goto_calls.append(url)
        self.url = url

    async def title(self) -> str:
        return "Example"

    def locator(self, selector: str) -> FakeBody:
        assert selector == "body"
        return FakeBody()


class FakeRunStore:
    def __init__(self) -> None:
        self.actions_used = 0
        self.events: list[tuple[str, dict[str, object]]] = []
        self.run = SimpleNamespace(
            tenant_id="tenant-a",
            run_id="run-a",
            created_by="user-a",
            status=SimpleNamespace(value="running"),
            cancel_requested=False,
            created_at=datetime.now(UTC).isoformat(),
            max_duration_seconds=600,
            max_page_chars=1000,
        )

    def get_run(self, tenant_id: str, run_id: str):
        assert tenant_id == "tenant-a"
        assert run_id == "run-a"
        return self.run

    def append_event(self, tenant_id: str, run_id: str, event_type: str, payload):
        self.events.append((event_type, dict(payload)))

    def consume_action_budget(self, tenant_id: str, run_id: str):
        self.actions_used += 1


def make_manifest() -> AgentManifest:
    return AgentManifest.from_dict({
        "schema_version": 1,
        "slug": "read-only-helper",
        "name": "Read only helper",
        "version": "1.0.0",
        "description": "A test agent",
        "publisher_id": "publisher_a",
        "runtime": "python3.12",
        "entrypoint": "agent.main:run",
        "permissions": {
            "actions": ["browser.navigate", "browser.read"],
            "domains": ["example.com"],
            "data_access": [],
        },
    })


def make_runtime(effect: RuleEffect, action: str):
    manifest = make_manifest()
    policy = Policy(rules=(
        PolicyRule(
            id="tenant-rule",
            effect=effect,
            action=action,
            resource="example.com",
        ),
    ))
    engine = ManifestBoundAgentProof(policy, manifest)
    store = FakeRunStore()
    page = FakePage()
    runtime = PolicyGatedBrowserRuntime(
        page,
        engine,
        agent_id=manifest.slug,
        principal=Principal("user-a"),
        allowed_domains=("example.com",),
        run_store=store,
        tenant_id="tenant-a",
        run_id="run-a",
    )
    return runtime, store, page, engine, policy, manifest


def make_approved_authorization(instruction: ResumeInstruction, engine, manifest):
    revision = policy_revision_digest(engine.policy)
    approval = ApprovalAuthorization(
        tenant_id="tenant-a",
        run_id="run-a",
        attempt_id="attempt-a",
        step_index=instruction.step_index,
        action="browser.read" if instruction.action == "read_page" else "browser.navigate",
        resource=instruction.resource,
        plan_digest="a" * 64,
        manifest_digest=manifest.content_digest(),
        policy_revision=revision,
        approval_digest="b" * 64,
    )
    decision = Decision(
        DecisionStatus.REQUIRE_APPROVAL,
        "human approval already recorded",
        ("tenant-rule",),
        True,
    )
    return ResumeInstructionAuthorization(
        instruction=instruction,
        decision=decision,
        policy_revision=revision,
        approval=approval,
    )


def make_grant(authorization: ResumeInstructionAuthorization):
    approval = authorization.approval
    assert approval is not None
    return ConsumedBrowserExecutionGrant(
        tenant_id=approval.tenant_id,
        attempt_id=approval.attempt_id,
        run_id=approval.run_id,
        step_index=approval.step_index,
        action=approval.action,
        resource=approval.resource,
        approval_digest=approval.approval_digest,
        checkpoint_digest="c" * 64,
        lease_owner="worker-a",
        lease_token="lease-token-a",
        consumed_at=datetime.now(UTC),
    )


@async_test
async def test_approved_read_executes_only_with_matching_consumed_grant() -> None:
    runtime, store, page, engine, _, manifest = make_runtime(
        RuleEffect.REQUIRE_APPROVAL, "browser.read"
    )
    instruction = ResumeInstruction(
        purpose="approved_action",
        step_index=4,
        action="read_page",
        resource="example.com",
    )
    authorization = make_approved_authorization(instruction, engine, manifest)

    await runtime.start()
    result = await runtime.execute_resume_instruction(
        authorization,
        expected_lease_owner="worker-a",
        expected_lease_token="lease-token-a",
        execution_grant=make_grant(authorization),
    )

    assert result.executed is True
    assert result.decision.status is DecisionStatus.REQUIRE_APPROVAL
    assert result.output is not None
    assert result.output["text"] == "visible page content"
    assert store.actions_used == 1
    assert page.goto_calls == []
    assert any(event == "worker.resume_step_completed" for event, _ in store.events)


@async_test
async def test_approved_action_without_grant_fails_before_budget_or_page_read() -> None:
    runtime, store, _, engine, _, manifest = make_runtime(
        RuleEffect.REQUIRE_APPROVAL, "browser.read"
    )
    instruction = ResumeInstruction(
        purpose="approved_action",
        step_index=4,
        action="read_page",
        resource="example.com",
    )
    authorization = make_approved_authorization(instruction, engine, manifest)

    await runtime.start()
    with pytest.raises(PermissionError, match="consumed durable execution grant"):
        await runtime.execute_resume_instruction(
            authorization, expected_lease_owner="worker-a",
            expected_lease_token="lease-token-a",
        )

    assert store.actions_used == 0


@async_test
async def test_mismatched_grant_cannot_authorize_another_action() -> None:
    runtime, store, _, engine, _, manifest = make_runtime(
        RuleEffect.REQUIRE_APPROVAL, "browser.read"
    )
    instruction = ResumeInstruction(
        purpose="approved_action",
        step_index=4,
        action="read_page",
        resource="example.com",
    )
    authorization = make_approved_authorization(instruction, engine, manifest)
    forged = ConsumedBrowserExecutionGrant(
        tenant_id="tenant-a",
        attempt_id="attempt-a",
        run_id="run-a",
        step_index=4,
        action="browser.read",
        resource="example.com",
        approval_digest="d" * 64,
        checkpoint_digest="c" * 64,
        lease_owner="worker-a",
        lease_token="lease-token-a",
        consumed_at=datetime.now(UTC),
    )

    await runtime.start()
    with pytest.raises(PermissionError, match="does not match"):
        await runtime.execute_resume_instruction(
            authorization,
            expected_lease_owner="worker-a",
            expected_lease_token="lease-token-a",
            execution_grant=forged
        )

    assert store.actions_used == 0


@async_test
async def test_bootstrap_navigation_requires_fresh_allow_and_no_grant() -> None:
    runtime, store, page, _engine, policy, _ = make_runtime(
        RuleEffect.ALLOW, "browser.navigate"
    )
    instruction = ResumeInstruction(
        purpose="bootstrap",
        step_index=2,
        action="navigate",
        resource="example.com",
        url="https://example.com/context",
    )
    revision = policy_revision_digest(policy)
    authorization = ResumeInstructionAuthorization(
        instruction=instruction,
        decision=Decision(DecisionStatus.ALLOW, "fresh allow", ("tenant-rule",)),
        policy_revision=revision,
    )

    await runtime.start()
    result = await runtime.execute_resume_instruction(
        authorization, expected_lease_owner="worker-a",
        expected_lease_token="lease-token-a",
    )

    assert result.executed is True
    assert page.goto_calls == ["https://example.com/context"]
    assert store.actions_used == 1


@async_test
async def test_continuation_cannot_reuse_approval_or_grant() -> None:
    runtime, store, _, _engine, policy, manifest = make_runtime(
        RuleEffect.ALLOW, "browser.read"
    )
    instruction = ResumeInstruction(
        purpose="continuation",
        step_index=5,
        action="read_page",
        resource="example.com",
    )
    revision = policy_revision_digest(policy)
    approval = ApprovalAuthorization(
        tenant_id="tenant-a",
        run_id="run-a",
        attempt_id="attempt-a",
        step_index=5,
        action="browser.read",
        resource="example.com",
        plan_digest="a" * 64,
        manifest_digest=manifest.content_digest(),
        policy_revision=revision,
        approval_digest="b" * 64,
    )
    authorization = ResumeInstructionAuthorization(
        instruction=instruction,
        decision=Decision(DecisionStatus.ALLOW, "fresh allow"),
        policy_revision=revision,
        approval=approval,
    )

    await runtime.start()
    with pytest.raises(PermissionError, match="cannot be reused"):
        await runtime.execute_resume_instruction(
            authorization,
            expected_lease_owner="worker-a",
            expected_lease_token="lease-token-a",
            execution_grant=make_grant(authorization),
        )

    assert store.actions_used == 0


@async_test
async def test_runtime_rejects_policy_change_after_authorization() -> None:
    runtime, store, _, engine, _, manifest = make_runtime(
        RuleEffect.REQUIRE_APPROVAL, "browser.read"
    )
    instruction = ResumeInstruction(
        purpose="approved_action",
        step_index=4,
        action="read_page",
        resource="example.com",
    )
    authorization = make_approved_authorization(instruction, engine, manifest)
    engine.policy = Policy(rules=(
        PolicyRule(
            id="new-rule",
            effect=RuleEffect.REQUIRE_APPROVAL,
            action="browser.read",
            resource="example.com",
        ),
    ))

    await runtime.start()
    with pytest.raises(PermissionError, match="active policy changed"):
        await runtime.execute_resume_instruction(
            authorization,
            expected_lease_owner="worker-a",
            expected_lease_token="lease-token-a",
            execution_grant=make_grant(authorization),
        )

    assert store.actions_used == 0


@async_test
async def test_cancelled_run_cannot_execute_resume_instruction() -> None:
    runtime, store, _, _engine, policy, _ = make_runtime(
        RuleEffect.ALLOW, "browser.read"
    )
    store.run.cancel_requested = True
    instruction = ResumeInstruction(
        purpose="continuation",
        step_index=5,
        action="read_page",
        resource="example.com",
    )
    authorization = ResumeInstructionAuthorization(
        instruction=instruction,
        decision=Decision(DecisionStatus.ALLOW, "fresh allow"),
        policy_revision=policy_revision_digest(policy),
    )

    await runtime.start()
    with pytest.raises(RuntimeError, match="cancellation"):
        await runtime.execute_resume_instruction(
            authorization, expected_lease_owner="worker-a",
            expected_lease_token="lease-token-a",
        )

    assert store.actions_used == 0


@async_test
async def test_consumed_grant_is_bound_to_the_exact_queue_lease_token() -> None:
    runtime, store, _, engine, _, manifest = make_runtime(
        RuleEffect.REQUIRE_APPROVAL, "browser.read"
    )
    instruction = ResumeInstruction(
        purpose="approved_action",
        step_index=4,
        action="read_page",
        resource="example.com",
    )
    authorization = make_approved_authorization(instruction, engine, manifest)
    stale_worker_grant = replace(
        make_grant(authorization), lease_token="expired-lease-token"
    )

    await runtime.start()
    with pytest.raises(PermissionError, match="does not match"):
        await runtime.execute_resume_instruction(
            authorization,
            expected_lease_owner="worker-a",
            expected_lease_token="lease-token-a",
            execution_grant=stale_worker_grant,
        )

    assert store.actions_used == 0


@async_test
async def test_resume_runtime_rejects_different_authoritative_run_creator() -> None:
    runtime, store, _, _, policy, _ = make_runtime(
        RuleEffect.ALLOW, "browser.read"
    )
    store.run.created_by = "another-user"
    instruction = ResumeInstruction(
        purpose="continuation",
        step_index=5,
        action="read_page",
        resource="example.com",
    )
    authorization = ResumeInstructionAuthorization(
        instruction=instruction,
        decision=Decision(DecisionStatus.ALLOW, "fresh allow"),
        policy_revision=policy_revision_digest(policy),
    )

    await runtime.start()
    with pytest.raises(PermissionError, match="run creator"):
        await runtime.execute_resume_instruction(
            authorization, expected_lease_owner="worker-a",
            expected_lease_token="lease-token-a",
        )

    assert store.actions_used == 0


@async_test
async def test_resume_runtime_rechecks_live_queue_lease_immediately_before_browser_call() -> None:
    runtime, store, page, engine, _policy, manifest = make_runtime(
        RuleEffect.REQUIRE_APPROVAL, "browser.navigate"
    )
    instruction = ResumeInstruction(
        purpose="approved_action",
        step_index=4,
        action="navigate",
        resource="example.com",
        url="https://example.com/approved",
    )
    authorization = make_approved_authorization(instruction, engine, manifest)
    await runtime.start()

    with pytest.raises(PermissionError, match="lease is no longer active"):
        await runtime.execute_resume_instruction(
            authorization,
            expected_lease_owner="worker-a",
            expected_lease_token="lease-token-a",
            execution_grant=make_grant(authorization),
            lease_guard=lambda: False,
        )

    assert page.goto_calls == []
    assert store.actions_used == 1
