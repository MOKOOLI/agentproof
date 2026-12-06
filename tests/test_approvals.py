from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from agentproof import Principal, ToolAction
from agentproof.approvals import ApprovalManager, action_digest


def make_action(**overrides):
    values = {
        "agent": "billing-agent",
        "principal": Principal("user-42", ("billing", "reviewer")),
        "action": "invoice.refund",
        "resource": "invoice:9001",
        "context": {"amount": 125, "currency": "USD"},
        "request_id": "req-abc",
    }
    values.update(overrides)
    return ToolAction(**values)


def test_approval_is_bound_to_exact_action_and_policy_version():
    manager = ApprovalManager()
    action = make_action()
    grant = manager.approve(action, policy_version="policy-v7", approved_by="admin-1")

    receipt = manager.consume(grant.token, action, policy_version="policy-v7")

    assert receipt is not None
    assert receipt.approved_by == "admin-1"
    assert receipt.action_digest == grant.action_digest
    assert manager.consume(grant.token, action, policy_version="policy-v7") is None


@pytest.mark.parametrize(
    "changed_action",
    [
        make_action(action="invoice.delete"),
        make_action(resource="invoice:9002"),
        make_action(principal=Principal("user-99", ("billing", "reviewer"))),
        make_action(principal=Principal("user-42", ("billing",))),
        make_action(context={"amount": 126, "currency": "USD"}),
        make_action(agent="other-agent"),
        make_action(request_id="req-other"),
    ],
)
def test_approval_cannot_be_reused_for_a_different_action(changed_action):
    manager = ApprovalManager()
    grant = manager.approve(make_action(), policy_version="policy-v7", approved_by="admin-1")

    assert manager.consume(grant.token, changed_action, policy_version="policy-v7") is None


def test_approval_is_bound_to_policy_version():
    manager = ApprovalManager()
    action = make_action()
    grant = manager.approve(action, policy_version="policy-v7", approved_by="admin-1")

    assert manager.consume(grant.token, action, policy_version="policy-v8") is None
    assert manager.consume(grant.token, action, policy_version="policy-v7") is not None


def test_expired_approval_cannot_be_consumed():
    manager = ApprovalManager()
    issued_at = datetime(2026, 12, 6, tzinfo=UTC)
    action = make_action()
    grant = manager.approve(
        action,
        policy_version="policy-v7",
        approved_by="admin-1",
        ttl_seconds=30,
        now=issued_at,
    )

    assert manager.consume(
        grant.token,
        action,
        policy_version="policy-v7",
        now=issued_at + timedelta(seconds=31),
    ) is None


def test_concurrent_consumption_succeeds_exactly_once():
    manager = ApprovalManager()
    action = make_action()
    grant = manager.approve(action, policy_version="policy-v7", approved_by="admin-1")

    def consume_once():
        return manager.consume(grant.token, action, policy_version="policy-v7")

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: consume_once(), range(16)))

    assert sum(result is not None for result in results) == 1


def test_action_digest_is_stable_for_mapping_key_order_and_role_order():
    first = make_action(
        context={"nested": {"a": 1, "b": 2}},
        principal=Principal("user-42", ("billing", "reviewer")),
    )
    second = make_action(
        context={"nested": {"b": 2, "a": 1}},
        principal=Principal("user-42", ("reviewer", "billing")),
    )

    assert action_digest(first, "policy-v7") == action_digest(second, "policy-v7")


def test_non_json_context_is_rejected():
    with pytest.raises(ValueError, match="JSON-compatible"):
        action_digest(make_action(context={"unsafe": object()}), "policy-v7")


@pytest.mark.parametrize("ttl", [0, -1, True, float("nan"), float("inf")])
def test_invalid_ttl_is_rejected(ttl):
    with pytest.raises(ValueError, match="ttl_seconds"):
        ApprovalManager().approve(
            make_action(),
            policy_version="policy-v7",
            approved_by="admin-1",
            ttl_seconds=ttl,
        )
