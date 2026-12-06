from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from agentproof import Principal, ToolAction
from agentproof.approvals import ApprovalManager, action_digest
from agentproof.sqlite_store import SQLiteApprovalStore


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


def test_sqlite_grant_survives_manager_and_store_recreation(tmp_path):
    database = tmp_path / "approvals.sqlite3"
    action = make_action()
    first_manager = ApprovalManager(store=SQLiteApprovalStore(database))
    grant = first_manager.approve(
        action, policy_version="policy-v7", approved_by="verified-admin-1"
    )

    second_manager = ApprovalManager(store=SQLiteApprovalStore(database))
    receipt = second_manager.consume(
        grant.token, action, policy_version="policy-v7"
    )

    assert receipt is not None
    assert receipt.approved_by == "verified-admin-1"
    assert second_manager.consume(
        grant.token, action, policy_version="policy-v7"
    ) is None


def test_sqlite_consumption_is_atomic_across_independent_store_instances(tmp_path):
    database = tmp_path / "concurrent.sqlite3"
    action = make_action()
    manager = ApprovalManager(store=SQLiteApprovalStore(database))
    grant = manager.approve(
        action, policy_version="policy-v7", approved_by="verified-admin-1"
    )

    def consume_once(_):
        independent_manager = ApprovalManager(store=SQLiteApprovalStore(database))
        return independent_manager.consume(
            grant.token, action, policy_version="policy-v7"
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(consume_once, range(16)))

    assert sum(result is not None for result in results) == 1


def test_sqlite_wrong_action_does_not_consume_valid_grant(tmp_path):
    database = tmp_path / "wrong-action.sqlite3"
    manager = ApprovalManager(store=SQLiteApprovalStore(database))
    action = make_action()
    grant = manager.approve(
        action, policy_version="policy-v7", approved_by="verified-admin-1"
    )

    assert manager.consume(
        grant.token,
        make_action(resource="invoice:other"),
        policy_version="policy-v7",
    ) is None
    assert manager.consume(
        grant.token, action, policy_version="policy-v7"
    ) is not None


def test_sqlite_expired_grant_is_persistently_consumed(tmp_path):
    database = tmp_path / "expired.sqlite3"
    issued_at = datetime(2026, 12, 6, tzinfo=UTC)
    action = make_action()
    manager = ApprovalManager(store=SQLiteApprovalStore(database))
    grant = manager.approve(
        action,
        policy_version="policy-v7",
        approved_by="verified-admin-1",
        ttl_seconds=5,
        now=issued_at,
    )

    assert manager.consume(
        grant.token,
        action,
        policy_version="policy-v7",
        now=issued_at + timedelta(seconds=6),
    ) is None
    reopened = ApprovalManager(store=SQLiteApprovalStore(database))
    assert reopened.consume(
        grant.token,
        action,
        policy_version="policy-v7",
        now=issued_at + timedelta(seconds=7),
    ) is None


def test_sqlite_database_does_not_store_raw_approval_token(tmp_path):
    database = tmp_path / "token-digest.sqlite3"
    manager = ApprovalManager(store=SQLiteApprovalStore(database))
    grant = manager.approve(
        make_action(), policy_version="policy-v7", approved_by="verified-admin-1"
    )

    raw_database = database.read_bytes()
    assert grant.token.encode("utf-8") not in raw_database


def test_sqlite_store_rejects_memory_database(tmp_path):
    with pytest.raises(ValueError, match="file-backed"):
        SQLiteApprovalStore(":memory:")


def test_sqlite_store_rejects_nonpositive_timeout(tmp_path):
    with pytest.raises(ValueError, match="timeout_seconds"):
        SQLiteApprovalStore(tmp_path / "invalid.sqlite3", timeout_seconds=0)
