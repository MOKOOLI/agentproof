from __future__ import annotations

import pytest

from agentproof.browser_approvals import SQLiteBrowserApprovalStore
from agentproof.browser_runs import BrowserRunStatus, SQLiteBrowserRunStore


def setup(tmp_path):
    runs = SQLiteBrowserRunStore(tmp_path / "approvals.sqlite")
    run = runs.create_run("tenant-a", "requester", "web-agent", "1.0.0")
    runs.transition("tenant-a", run.run_id, BrowserRunStatus.RUNNING)
    runs.pause_for_approval(
        "tenant-a", run.run_id,
        {"index": 2, "action": "browser.navigate", "resource": "example.com",
         "plan_digest": "a" * 64, "manifest_digest": "b" * 64,
         "policy_revision": "c" * 64},
    )
    approvals = SQLiteBrowserApprovalStore(runs)
    return runs, run, approvals


def test_request_persists_idempotent_digest_bound_approval_and_event(tmp_path):
    runs, run, approvals = setup(tmp_path)
    first = approvals.request(
        "tenant-a", run.run_id, "requester",
        step_index=2, action="browser.navigate", resource="example.com",
    )
    second = approvals.request(
        "tenant-a", run.run_id, "requester",
        step_index=2, action="browser.navigate", resource="example.com",
    )

    assert first == second
    assert first.status == "pending"
    assert first.request_digest
    assert first.plan_digest == "a" * 64
    assert first.manifest_digest == "b" * 64
    assert first.policy_revision == "c" * 64
    assert approvals.get("tenant-b", first.approval_id) is None
    events = runs.list_events("tenant-a", run.run_id)
    assert events[-1].event_type == "approval.requested"


def test_request_rejects_action_or_resource_not_in_checkpoint(tmp_path):
    _, run, approvals = setup(tmp_path)
    with pytest.raises(ValueError, match="checkpoint"):
        approvals.request(
            "tenant-a", run.run_id, "requester",
            step_index=2, action="browser.read", resource="example.com",
        )
    with pytest.raises(ValueError, match="checkpoint"):
        approvals.request(
            "tenant-a", run.run_id, "requester",
            step_index=2, action="browser.navigate", resource="other.example",
        )


def test_approval_requires_different_approver_and_exact_digest(tmp_path):
    _, run, approvals = setup(tmp_path)
    approval = approvals.request(
        "tenant-a", run.run_id, "requester",
        step_index=2, action="browser.navigate", resource="example.com",
    )
    with pytest.raises(PermissionError, match="own"):
        approvals.decide(
            "tenant-a", approval.approval_id, "requester",
            decision="approved", expected_request_digest=approval.request_digest,
        )
    with pytest.raises(ValueError, match="digest"):
        approvals.decide(
            "tenant-a", approval.approval_id, "reviewer",
            decision="approved", expected_request_digest="0" * 64,
        )

    decided = approvals.decide(
        "tenant-a", approval.approval_id, "reviewer",
        decision="approved", expected_request_digest=approval.request_digest,
        reason="Reviewed and authorized",
    )
    assert decided.status == "approved"
    assert decided.decided_by == "reviewer"
    assert decided.reason == "Reviewed and authorized"

    with pytest.raises(ValueError, match="already been decided"):
        approvals.decide(
            "tenant-a", approval.approval_id, "reviewer-2",
            decision="denied", expected_request_digest=approval.request_digest,
        )


def test_denial_is_durable_and_tenant_scoped(tmp_path):
    _, run, approvals = setup(tmp_path)
    approval = approvals.request(
        "tenant-a", run.run_id, "requester",
        step_index=2, action="browser.navigate", resource="example.com",
    )
    denied = approvals.decide(
        "tenant-a", approval.approval_id, "admin",
        decision="denied", expected_request_digest=approval.request_digest,
        reason="Outside approved scope",
    )
    assert denied.status == "denied"
    assert approvals.list_for_run("tenant-b", run.run_id) == ()


def test_request_requires_run_to_be_awaiting_approval(tmp_path):
    runs = SQLiteBrowserRunStore(tmp_path / "approvals.sqlite")
    run = runs.create_run("tenant-a", "requester", "web-agent", "1.0.0")
    approvals = SQLiteBrowserApprovalStore(runs)
    with pytest.raises(ValueError, match="awaiting approval"):
        approvals.request(
            "tenant-a", run.run_id, "requester",
            step_index=0, action="browser.read", resource="example.com",
        )


def test_only_run_creator_can_open_approval_request(tmp_path):
    _, run, approvals = setup(tmp_path)
    with pytest.raises(PermissionError, match="run creator"):
        approvals.request(
            "tenant-a", run.run_id, "different-tenant-member",
            step_index=0, action="browser.navigate", resource="example.com",
        )
