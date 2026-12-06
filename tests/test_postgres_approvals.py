from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from agentproof import ApprovalManager, Principal, ToolAction
from agentproof.postgres_store import PostgresApprovalStore

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="PostgreSQL integration DSN not configured")


def make_action() -> ToolAction:
    return ToolAction(
        agent="billing-agent",
        principal=Principal("user-42", ("billing", "reviewer")),
        action="invoice.refund",
        resource="invoice:9001",
        context={"amount": 125, "currency": "USD"},
        request_id=f"req-{uuid4()}",
    )


def make_manager() -> ApprovalManager:
    assert DSN is not None
    return ApprovalManager(
        store=PostgresApprovalStore(DSN, table_name="agentproof_test_approvals")
    )


def test_postgres_grant_survives_manager_recreation_and_is_single_use():
    action = make_action()
    grant = make_manager().approve(
        action, policy_version="policy-v1", approved_by="admin:42"
    )

    receipt = make_manager().consume(
        grant.token, action, policy_version="policy-v1"
    )
    assert receipt is not None
    assert receipt.approved_by == "admin:42"
    assert make_manager().consume(
        grant.token, action, policy_version="policy-v1"
    ) is None


def test_postgres_only_one_independent_worker_consumes_a_grant():
    action = make_action()
    grant = make_manager().approve(
        action, policy_version="policy-v1", approved_by="admin:42"
    )

    def consume_once(_: int):
        return make_manager().consume(
            grant.token, action, policy_version="policy-v1"
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(consume_once, range(16)))

    assert sum(result is not None for result in results) == 1


def test_postgres_mismatch_does_not_consume_and_expiry_does():
    action = make_action()
    now = datetime.now(UTC)
    manager = make_manager()
    grant = manager.approve(
        action,
        policy_version="policy-v1",
        approved_by="admin:42",
        ttl_seconds=5,
        now=now,
    )

    assert manager.consume(
        grant.token,
        make_action(),
        policy_version="policy-v1",
        now=now,
    ) is None
    assert manager.consume(
        grant.token,
        action,
        policy_version="policy-v1",
        now=now + timedelta(seconds=6),
    ) is None
    assert make_manager().consume(
        grant.token,
        action,
        policy_version="policy-v1",
        now=now + timedelta(seconds=7),
    ) is None
