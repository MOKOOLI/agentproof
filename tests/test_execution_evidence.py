from datetime import UTC, datetime, timedelta

import pytest

from agentproof import DecisionStatus, Principal, ToolAction
from agentproof.execution_evidence import create_execution_evidence


def make_action():
    return ToolAction(
        agent="billing-agent",
        principal=Principal("user-7", ("operator",)),
        action="invoice.send",
        resource="invoice:123",
        context={"channel": "email"},
        request_id="req-123",
    )


def test_create_successful_execution_evidence():
    started = datetime(2026, 12, 6, 10, tzinfo=UTC)
    completed = started + timedelta(milliseconds=120)
    evidence = create_execution_evidence(
        make_action(),
        policy_version="policy-v3",
        decision=DecisionStatus.ALLOW,
        outcome="succeeded",
        executor_id="billing-api",
        started_at=started,
        completed_at=completed,
        result_digest="a" * 64,
    )

    assert evidence.schema == "agentproof.execution.v1"
    assert evidence.outcome == "succeeded"
    assert evidence.decision == "ALLOW"
    assert evidence.result_digest == "a" * 64
    assert evidence.error_type is None
    assert evidence.started_at.endswith("+00:00")
    assert len(evidence.event_id) == 36
    assert evidence.to_dict()["action_digest"] == evidence.action_digest


def test_create_failed_execution_evidence():
    started = datetime.now(UTC)
    evidence = create_execution_evidence(
        make_action(),
        policy_version="policy-v3",
        decision=DecisionStatus.ALLOW,
        outcome="failed",
        executor_id="billing-api",
        started_at=started,
        completed_at=started + timedelta(seconds=1),
        error_type="TimeoutError",
    )
    assert evidence.outcome == "failed"
    assert evidence.error_type == "TimeoutError"
    assert evidence.result_digest is None


@pytest.mark.parametrize("decision", [DecisionStatus.DENY, DecisionStatus.REQUIRE_APPROVAL])
def test_non_allow_decision_cannot_create_execution_evidence(decision):
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="ALLOW"):
        create_execution_evidence(
            make_action(),
            policy_version="policy-v3",
            decision=decision,
            outcome="succeeded",
            executor_id="billing-api",
            started_at=now,
            completed_at=now,
        )


def test_rejects_naive_or_reversed_timestamps():
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="timezone-aware"):
        create_execution_evidence(
            make_action(),
            policy_version="policy-v3",
            decision=DecisionStatus.ALLOW,
            outcome="succeeded",
            executor_id="billing-api",
            started_at=datetime(2026, 12, 6),
            completed_at=now,
        )
    with pytest.raises(ValueError, match="precede"):
        create_execution_evidence(
            make_action(),
            policy_version="policy-v3",
            decision=DecisionStatus.ALLOW,
            outcome="succeeded",
            executor_id="billing-api",
            started_at=now,
            completed_at=now - timedelta(seconds=1),
        )


def test_failed_outcome_requires_error_type():
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="error_type"):
        create_execution_evidence(
            make_action(),
            policy_version="policy-v3",
            decision=DecisionStatus.ALLOW,
            outcome="failed",
            executor_id="billing-api",
            started_at=now,
            completed_at=now,
        )


def test_result_digest_must_be_sha256_hex():
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="SHA-256"):
        create_execution_evidence(
            make_action(),
            policy_version="policy-v3",
            decision=DecisionStatus.ALLOW,
            outcome="succeeded",
            executor_id="billing-api",
            started_at=now,
            completed_at=now,
            result_digest="not-a-digest",
        )
