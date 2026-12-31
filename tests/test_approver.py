from datetime import UTC, datetime

import pytest

from agentproof import (
    ApprovalManager,
    ApproverIdentity,
    AuthenticatedApprovalService,
    Decision,
    DecisionStatus,
    Principal,
    ToolAction,
)


def action():
    return ToolAction(
        agent="payments-agent",
        principal=Principal("customer-17", ("payments",)),
        action="payment.refund",
        resource="payment:123",
        context={"amount": 80, "currency": "EUR"},
        request_id="req-123",
    )


def approval_decision():
    return Decision(
        status=DecisionStatus.REQUIRE_APPROVAL,
        reason="Refunds above threshold require a human approver",
        approval_required=True,
    )


def test_service_uses_identity_resolved_from_trusted_context():
    observed_context = object()
    identity = ApproverIdentity(
        issuer="https://id.example.test",
        subject="security-admin-9",
        roles=("security-approver",),
    )
    service = AuthenticatedApprovalService(
        ApprovalManager(),
        identity_resolver=lambda context: identity if context is observed_context else None,
        authorize_approver=lambda approver, requested: (
            "security-approver" in approver.roles and requested.action == "payment.refund"
        ),
    )

    grant = service.approve(
        action(),
        approval_decision(),
        policy_version="payments-v4",
        authentication_context=observed_context,
        now=datetime(2026, 12, 6, tzinfo=UTC),
    )

    assert grant.token
    assert grant.policy_version == "payments-v4"


def test_service_namespaces_approver_subject_by_issuer():
    identity = ApproverIdentity(
        issuer="https://identity.example",
        subject="alice",
    )
    assert identity.qualified_subject == "https://identity.example::alice"


def test_service_rejects_missing_authenticated_identity():
    service = AuthenticatedApprovalService(
        ApprovalManager(),
        identity_resolver=lambda _: None,
        authorize_approver=lambda _identity, _action: True,
    )

    with pytest.raises(PermissionError, match="verified human"):
        service.approve(
            action(),
            approval_decision(),
            policy_version="payments-v4",
            authentication_context={"approved_by": "forged-admin"},
        )


def test_service_rejects_unauthorized_human():
    identity = ApproverIdentity("https://id.example", "ordinary-user")
    service = AuthenticatedApprovalService(
        ApprovalManager(),
        identity_resolver=lambda _: identity,
        authorize_approver=lambda _identity, _action: False,
    )

    with pytest.raises(PermissionError, match="not authorized"):
        service.approve(
            action(),
            approval_decision(),
            policy_version="payments-v4",
            authentication_context=object(),
        )


def test_service_rejects_approval_when_policy_did_not_require_it():
    identity = ApproverIdentity("https://id.example", "admin")
    service = AuthenticatedApprovalService(
        ApprovalManager(),
        identity_resolver=lambda _: identity,
        authorize_approver=lambda _identity, _action: True,
    )
    allow = Decision(status=DecisionStatus.ALLOW, reason="Allowed")

    with pytest.raises(PermissionError, match="only actions requiring approval"):
        service.approve(
            action(),
            allow,
            policy_version="payments-v4",
            authentication_context=object(),
        )


def test_service_does_not_accept_untyped_identity_from_resolver():
    service = AuthenticatedApprovalService(
        ApprovalManager(),
        identity_resolver=lambda _: {"issuer": "untrusted", "subject": "attacker"},
        authorize_approver=lambda _identity, _action: True,
    )

    with pytest.raises(TypeError, match="ApproverIdentity"):
        service.approve(
            action(),
            approval_decision(),
            policy_version="payments-v4",
            authentication_context=object(),
        )


def test_identity_rejects_empty_issuer_and_subject():
    with pytest.raises(ValueError, match="issuer"):
        ApproverIdentity("", "alice")
    with pytest.raises(ValueError, match="subject"):
        ApproverIdentity("https://id.example", " ")
