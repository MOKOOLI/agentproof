from __future__ import annotations

from dataclasses import dataclass, replace

import pytest

from agentproof.browser_worker import BrowserStep
from agentproof.resume_cursor import (
    build_trusted_resume_cursor,
    canonical_plan_digest,
)


@dataclass(frozen=True)
class Plan:
    steps: tuple[BrowserStep, ...]
    plan_digest: str
    manifest_digest: str


def make_plan() -> Plan:
    steps = (
        BrowserStep("navigate", "https://www.example.com/research"),
        BrowserStep("read_page"),
        BrowserStep("read_page"),
    )
    return Plan(
        steps=steps,
        plan_digest=canonical_plan_digest(steps),
        manifest_digest="b" * 64,
    )


def checkpoint(plan: Plan, *, index: int = 1) -> dict[str, object]:
    return {
        "index": index,
        "action": "browser.read",
        "resource": "www.example.com",
        "plan_digest": plan.plan_digest,
        "manifest_digest": plan.manifest_digest,
        "policy_revision": "c" * 64,
    }


def history(cp: dict[str, object]) -> list[dict[str, object]]:
    return [
        {"event_type": "worker.step_started", "payload": {"index": 0, "action": "navigate"}},
        {"event_type": "worker.step_completed", "payload": {"index": 0, "action": "navigate"}},
        {"event_type": "worker.step_started", "payload": {"index": 1, "action": "read_page"}},
        {"event_type": "worker.approval_required", "payload": cp},
    ]


def test_read_resume_cursor_points_to_exact_unfinished_step_without_replaying_completed_steps() -> None:
    plan = make_plan()
    cp = checkpoint(plan)
    cursor = build_trusted_resume_cursor(
        tenant_id="tenant-a",
        run_id="run-a",
        attempt_id="attempt-a",
        plan=plan,
        checkpoint=cp,
        events=history(cp),
    )

    assert cursor.step_index == 1
    assert cursor.action == "browser.read"
    assert cursor.bootstrap_url == "https://www.example.com/research"
    assert cursor.resource == "www.example.com"
    assert cursor.plan_digest == plan.plan_digest
    assert cursor.manifest_digest == plan.manifest_digest
    assert len(cursor.checkpoint_digest) == 64


def test_resume_cursor_for_approved_navigation_does_not_replay_prior_navigation() -> None:
    plan = make_plan()
    cp = {
        "index": 0,
        "action": "browser.navigate",
        "resource": "www.example.com",
        "plan_digest": plan.plan_digest,
        "manifest_digest": plan.manifest_digest,
        "policy_revision": "c" * 64,
    }
    events = [
        {"event_type": "worker.step_started", "payload": {"index": 0, "action": "navigate"}},
        {"event_type": "worker.approval_required", "payload": cp},
    ]

    cursor = build_trusted_resume_cursor(
        tenant_id="tenant-a", run_id="run-a", attempt_id="attempt-b",
        plan=plan, checkpoint=cp, events=events,
    )
    assert cursor.step_index == 0
    assert cursor.action == "browser.navigate"
    assert cursor.bootstrap_url is None


def test_resume_cursor_rejects_missing_completed_step() -> None:
    plan = make_plan()
    cp = checkpoint(plan)
    events = [event for event in history(cp) if event["event_type"] != "worker.step_completed"]
    with pytest.raises(PermissionError, match="contiguous, ordered"):
        build_trusted_resume_cursor(
            tenant_id="tenant-a", run_id="run-a", attempt_id="attempt-c",
            plan=plan, checkpoint=cp, events=events,
        )


def test_resume_cursor_rejects_out_of_order_completed_steps() -> None:
    plan = make_plan()
    cp = checkpoint(plan)
    events = [
        {"event_type": "worker.step_started", "payload": {"index": 1, "action": "read_page"}},
        {"event_type": "worker.step_completed", "payload": {"index": 0, "action": "navigate"}},
        {"event_type": "worker.step_started", "payload": {"index": 0, "action": "navigate"}},
        {"event_type": "worker.approval_required", "payload": cp},
    ]
    with pytest.raises(PermissionError, match="contiguous, ordered"):
        build_trusted_resume_cursor(
            tenant_id="tenant-a", run_id="run-a", attempt_id="attempt-out-of-order",
            plan=plan, checkpoint=cp, events=events,
        )


def test_resume_cursor_rejects_plan_or_checkpoint_tampering() -> None:
    plan = make_plan()
    cp = checkpoint(plan)
    with pytest.raises(PermissionError, match="different browser plan"):
        build_trusted_resume_cursor(
            tenant_id="tenant-a", run_id="run-a", attempt_id="attempt-d",
            plan=plan, checkpoint={**cp, "plan_digest": "d" * 64},
            events=history(cp),
        )

    tampered = replace(plan, steps=(BrowserStep("navigate", "https://evil.example/"),))
    with pytest.raises(PermissionError, match="digest does not match"):
        build_trusted_resume_cursor(
            tenant_id="tenant-a", run_id="run-a", attempt_id="attempt-e",
            plan=tampered, checkpoint=cp, events=history(cp),
        )


def test_resume_cursor_rejects_duplicate_or_multiple_approval_checkpoints() -> None:
    plan = make_plan()
    cp = checkpoint(plan)
    events = history(cp) + [{"event_type": "worker.approval_required", "payload": cp}]
    with pytest.raises(PermissionError, match="contiguous, ordered"):
        build_trusted_resume_cursor(
            tenant_id="tenant-a", run_id="run-a", attempt_id="attempt-f",
            plan=plan, checkpoint=cp, events=events,
        )


def test_resume_cursor_rejects_wrong_action_and_resource() -> None:
    plan = make_plan()
    cp = checkpoint(plan)
    with pytest.raises(PermissionError, match="action"):
        build_trusted_resume_cursor(
            tenant_id="tenant-a", run_id="run-a", attempt_id="attempt-g",
            plan=plan, checkpoint={**cp, "action": "browser.navigate"},
            events=history(cp),
        )
    with pytest.raises(PermissionError, match="resource"):
        build_trusted_resume_cursor(
            tenant_id="tenant-a", run_id="run-a", attempt_id="attempt-h",
            plan=plan, checkpoint={**cp, "resource": "evil.example"},
            events=history(cp),
        )



def test_resume_cursor_rejects_approval_event_with_wrong_step_index() -> None:
    plan = make_plan()
    cp = checkpoint(plan)
    events = history(cp)
    events[-1] = {
        "event_type": "worker.approval_required",
        "payload": {**cp, "index": 0},
    }
    with pytest.raises(PermissionError, match="event step index"):
        build_trusted_resume_cursor(
            tenant_id="tenant-a",
            run_id="run-a",
            attempt_id="attempt-wrong-event-index",
            plan=plan,
            checkpoint=cp,
            events=events,
        )


def test_resume_cursor_rejects_plan_with_missing_or_invalid_typed_fields() -> None:
    plan = make_plan()
    cp = checkpoint(plan)
    with pytest.raises(ValueError, match="step collection"):
        build_trusted_resume_cursor(
            tenant_id="tenant-a",
            run_id="run-a",
            attempt_id="attempt-invalid-steps",
            plan=replace(plan, steps=None),  # type: ignore[arg-type]
            checkpoint=cp,
            events=history(cp),
        )
    with pytest.raises(ValueError, match="digests are missing"):
        build_trusted_resume_cursor(
            tenant_id="tenant-a",
            run_id="run-a",
            attempt_id="attempt-invalid-digest",
            plan=replace(plan, plan_digest=None),  # type: ignore[arg-type]
            checkpoint=cp,
            events=history(cp),
        )



def test_resume_cursor_rejects_progress_event_action_not_matching_plan() -> None:
    plan = make_plan()
    cp = checkpoint(plan)
    events = history(cp)
    events[0] = {
        "event_type": "worker.step_started",
        "payload": {"index": 0, "action": "read_page"},
    }
    with pytest.raises(PermissionError, match="action does not match"):
        build_trusted_resume_cursor(
            tenant_id="tenant-a",
            run_id="run-a",
            attempt_id="attempt-wrong-progress-action",
            plan=plan,
            checkpoint=cp,
            events=events,
        )
