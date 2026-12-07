from __future__ import annotations

from dataclasses import dataclass, replace

import pytest

from agentproof.browser_worker import BrowserStep
from agentproof.resume_cursor import (
    TrustedResumeCursor,
    canonical_plan_digest,
    compute_resume_cursor_digest,
)
from agentproof.resume_plan import build_resume_instructions


@dataclass(frozen=True)
class Plan:
    steps: tuple[BrowserStep, ...]
    manifest_digest: str = "b" * 64

    @property
    def plan_digest(self) -> str:
        return canonical_plan_digest(self.steps)


def build(plan: Plan, cursor: TrustedResumeCursor):
    return build_resume_instructions(
        plan=plan,
        cursor=cursor,
        tenant_id="tenant-a",
        run_id="run-a",
        attempt_id="attempt-a",
    )


def cursor_for(
    plan: Plan,
    *,
    index: int,
    action: str,
    resource: str,
    bootstrap_url: str | None = None,
) -> TrustedResumeCursor:
    digest = compute_resume_cursor_digest(
        tenant_id="tenant-a",
        run_id="run-a",
        attempt_id="attempt-a",
        step_index=index,
        action=action,
        resource=resource,
        plan_digest=plan.plan_digest,
        manifest_digest=plan.manifest_digest,
        policy_revision="c" * 64,
    )
    return TrustedResumeCursor(
        tenant_id="tenant-a",
        run_id="run-a",
        attempt_id="attempt-a",
        step_index=index,
        action=action,
        resource=resource,
        bootstrap_url=bootstrap_url,
        plan_digest=plan.plan_digest,
        manifest_digest=plan.manifest_digest,
        policy_revision="c" * 64,
        checkpoint_digest=digest,
    )


def test_approved_navigation_resumes_at_checkpoint_without_replaying_prefix() -> None:
    plan = Plan((
        BrowserStep("navigate", "https://example.com/start"),
        BrowserStep("read_page"),
        BrowserStep("navigate", "https://example.com/next"),
        BrowserStep("read_page"),
    ))
    cursor = cursor_for(
        plan, index=2, action="browser.navigate", resource="example.com"
    )

    resumed = build(plan, cursor)

    assert [(item.purpose, item.step_index, item.action, item.resource) for item in resumed.instructions] == [
        ("approved_action", 2, "navigate", "example.com"),
        ("continuation", 3, "read_page", "example.com"),
    ]
    assert resumed.policy_revision == cursor.policy_revision
    assert all(item.step_index >= 2 for item in resumed.instructions)


def test_approved_read_bootstraps_context_once_but_does_not_replay_prior_logical_steps() -> None:
    plan = Plan((
        BrowserStep("navigate", "https://example.com/start"),
        BrowserStep("read_page"),
        BrowserStep("navigate", "https://example.com/context"),
        BrowserStep("read_page"),
        BrowserStep("navigate", "https://example.org/final"),
    ))
    cursor = cursor_for(
        plan,
        index=3,
        action="browser.read",
        resource="example.com",
        bootstrap_url="https://example.com/context",
    )

    resumed = build(plan, cursor)

    assert [(item.purpose, item.step_index, item.action, item.resource, item.url) for item in resumed.instructions] == [
        ("bootstrap", 2, "navigate", "example.com", "https://example.com/context"),
        ("approved_action", 3, "read_page", "example.com", None),
        ("continuation", 4, "navigate", "example.org", "https://example.org/final"),
    ]
    # Bootstrap is context reconstruction only, not a replay of the completed
    # logical step at index 2. The approved read and later suffix are distinct.
    assert sum(item.purpose == "bootstrap" for item in resumed.instructions) == 1
    assert not any(item.step_index < 2 for item in resumed.instructions)


def test_resume_rejects_plan_digest_mismatch() -> None:
    plan = Plan((BrowserStep("navigate", "https://example.com"),))
    cursor = cursor_for(
        plan, index=0, action="browser.navigate", resource="example.com"
    )
    changed = Plan((BrowserStep("navigate", "https://example.org"),))

    with pytest.raises(PermissionError, match="plan digest"):
        build(changed, cursor)


def test_resume_rejects_manifest_digest_mismatch() -> None:
    plan = Plan((BrowserStep("navigate", "https://example.com"),))
    cursor = cursor_for(
        plan, index=0, action="browser.navigate", resource="example.com"
    )
    changed = Plan(plan.steps, manifest_digest="d" * 64)

    with pytest.raises(PermissionError, match="manifest"):
        build(changed, cursor)


def test_resume_rejects_cursor_action_or_resource_mismatch() -> None:
    plan = Plan((BrowserStep("navigate", "https://example.com"),))
    wrong_action = cursor_for(
        plan, index=0, action="browser.read", resource="example.com"
    )
    wrong_resource = cursor_for(
        plan, index=0, action="browser.navigate", resource="other.example"
    )

    with pytest.raises(PermissionError, match="action"):
        build(plan, wrong_action)
    with pytest.raises(PermissionError, match="resource"):
        build(plan, wrong_resource)


def test_resume_rejects_forged_cursor_digest() -> None:
    plan = Plan((BrowserStep("navigate", "https://example.com"),))
    cursor = cursor_for(
        plan, index=0, action="browser.navigate", resource="example.com"
    )
    forged = replace(cursor, checkpoint_digest="0" * 64)

    with pytest.raises(PermissionError, match="integrity digest"):
        build(plan, forged)


def test_read_resume_requires_exact_prior_navigation_context() -> None:
    plan = Plan((
        BrowserStep("navigate", "https://example.com/start"),
        BrowserStep("read_page"),
    ))
    cursor = cursor_for(
        plan,
        index=1,
        action="browser.read",
        resource="example.com",
        bootstrap_url="https://example.com/other",
    )

    with pytest.raises(PermissionError, match="bootstrap"):
        build(plan, cursor)


def test_continuation_reads_are_bound_to_the_most_recent_navigation_host() -> None:
    plan = Plan((
        BrowserStep("navigate", "https://example.com/start"),
        BrowserStep("read_page"),
        BrowserStep("navigate", "https://example.org/next"),
        BrowserStep("read_page"),
    ))
    cursor = cursor_for(
        plan,
        index=1,
        action="browser.read",
        resource="example.com",
        bootstrap_url="https://example.com/start",
    )

    resumed = build(plan, cursor)

    assert [(item.step_index, item.action, item.resource) for item in resumed.instructions] == [
        (0, "navigate", "example.com"),
        (1, "read_page", "example.com"),
        (2, "navigate", "example.org"),
        (3, "read_page", "example.org"),
    ]


def test_resume_rejects_cursor_from_another_tenant_or_attempt() -> None:
    plan = Plan((BrowserStep("navigate", "https://example.com"),))
    cursor = cursor_for(
        plan, index=0, action="browser.navigate", resource="example.com"
    )

    with pytest.raises(PermissionError, match="identity mismatch"):
        build_resume_instructions(
            plan=plan, cursor=cursor, tenant_id="tenant-b",
            run_id="run-a", attempt_id="attempt-a",
        )
    with pytest.raises(PermissionError, match="identity mismatch"):
        build_resume_instructions(
            plan=plan, cursor=cursor, tenant_id="tenant-a",
            run_id="run-a", attempt_id="attempt-b",
        )
