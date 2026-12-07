from __future__ import annotations

from dataclasses import replace

import pytest

from agentproof.approval_gate import (
    ApprovalBinding,
    CurrentBrowserAction,
    validate_approved_browser_action,
)
from agentproof.models import Decision, DecisionStatus


def current_action() -> CurrentBrowserAction:
    return CurrentBrowserAction(
        tenant_id="tenant-a",
        run_id="run-a",
        requester_id="user-requester",
        step_index=2,
        action="browser.read",
        resource="www.example.com",
        plan_digest="a" * 64,
        manifest_digest="b" * 64,
        policy_revision="c" * 64,
    )


def approved_binding() -> ApprovalBinding:
    current = current_action()
    return ApprovalBinding(
        tenant_id=current.tenant_id,
        run_id=current.run_id,
        attempt_id="attempt-a",
        requested_by=current.requester_id,
        decided_by="user-approver",
        status="approved",
        step_index=current.step_index,
        action=current.action,
        resource=current.resource,
        plan_digest=current.plan_digest,
        manifest_digest=current.manifest_digest,
        policy_revision=current.policy_revision,
    )


def approval_required() -> Decision:
    return Decision(
        status=DecisionStatus.REQUIRE_APPROVAL,
        reason="human approval required",
        approval_required=True,
    )


def test_approval_is_bound_to_exact_action_and_current_policy() -> None:
    authorization = validate_approved_browser_action(
        approval_required(), approved_binding(), current_action()
    )
    assert authorization.tenant_id == "tenant-a"
    assert authorization.run_id == "run-a"
    assert authorization.attempt_id == "attempt-a"
    assert authorization.step_index == 2
    assert authorization.action == "browser.read"
    assert authorization.resource == "www.example.com"
    assert len(authorization.approval_digest) == 64


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tenant_id", "tenant-b"),
        ("run_id", "run-b"),
        ("step_index", 3),
        ("action", "browser.navigate"),
        ("resource", "evil.example"),
        ("plan_digest", "d" * 64),
        ("manifest_digest", "e" * 64),
        ("policy_revision", "f" * 64),
    ],
)
def test_approval_cannot_be_reused_for_different_action_binding(
    field: str, value: object
) -> None:
    with pytest.raises(PermissionError, match="approval"):
        validate_approved_browser_action(
            approval_required(),
            replace(approved_binding(), **{field: value}),
            current_action(),
        )


def test_explicit_policy_deny_can_never_be_overridden_by_approval() -> None:
    denied = Decision(
        status=DecisionStatus.DENY,
        reason="explicit deny",
        approval_required=True,
    )
    with pytest.raises(PermissionError, match="explicitly denies"):
        validate_approved_browser_action(denied, approved_binding(), current_action())


def test_approval_is_not_used_when_fresh_policy_no_longer_requires_approval() -> None:
    allowed = Decision(status=DecisionStatus.ALLOW, reason="policy allows")
    with pytest.raises(PermissionError, match="only for REQUIRE_APPROVAL"):
        validate_approved_browser_action(allowed, approved_binding(), current_action())


def test_pending_or_self_approved_checkpoint_is_rejected() -> None:
    with pytest.raises(PermissionError, match="not approved"):
        validate_approved_browser_action(
            approval_required(),
            replace(approved_binding(), status="pending"),
            current_action(),
        )
    with pytest.raises(PermissionError, match="independent approver"):
        validate_approved_browser_action(
            approval_required(),
            replace(approved_binding(), decided_by="user-requester"),
            current_action(),
        )


def test_requester_and_tenant_identity_must_match_current_run() -> None:
    with pytest.raises(PermissionError, match="requester"):
        validate_approved_browser_action(
            approval_required(),
            replace(approved_binding(), requested_by="another-user"),
            current_action(),
        )
    with pytest.raises(PermissionError, match="tenant_id"):
        validate_approved_browser_action(
            approval_required(),
            approved_binding(),
            replace(current_action(), tenant_id="tenant-other"),
        )


def test_policy_decision_must_explicitly_require_approval() -> None:
    malformed = Decision(
        status=DecisionStatus.REQUIRE_APPROVAL,
        reason="approval status missing",
        approval_required=False,
    )
    with pytest.raises(PermissionError, match="not marked approval-required"):
        validate_approved_browser_action(
            malformed, approved_binding(), current_action()
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("attempt_id", ""),
        ("requested_by", "   "),
        ("decided_by", "   "),
        ("step_index", True),
        ("step_index", -1),
    ],
)
def test_malformed_approval_identity_and_step_are_rejected(
    field: str, value: object
) -> None:
    with pytest.raises(ValueError):
        validate_approved_browser_action(
            approval_required(),
            replace(approved_binding(), **{field: value}),
            current_action(),
        )
