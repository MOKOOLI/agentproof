from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from agentproof.browser_runs import BrowserRunStatus, SQLiteBrowserRunStore


def create_store(tmp_path):
    return SQLiteBrowserRunStore(tmp_path / "runs.sqlite")


def create_run(store, *, tenant_id: str = "tenant-a", max_actions: int = 2):
    return store.create_run(
        tenant_id,
        "user-1",
        "web-research",
        "1.0.0",
        max_actions=max_actions,
        max_duration_seconds=900,
        max_page_chars=5000,
    )


def test_create_run_records_initial_event_and_is_tenant_scoped(tmp_path) -> None:
    store = create_store(tmp_path)
    run = create_run(store)

    assert run.status is BrowserRunStatus.QUEUED
    assert run.actions_used == 0
    assert store.get_run("tenant-a", run.run_id) == run
    assert store.get_run("tenant-b", run.run_id) is None
    assert store.list_events("tenant-b", run.run_id) == ()

    events = store.list_events("tenant-a", run.run_id)
    assert len(events) == 1
    assert events[0].sequence == 1
    assert events[0].event_type == "run.created"
    assert events[0].payload["agent_slug"] == "web-research"


def test_transitions_and_action_budget_are_atomic_and_sequenced(tmp_path) -> None:
    store = create_store(tmp_path)
    run = create_run(store, max_actions=2)

    running = store.transition("tenant-a", run.run_id, BrowserRunStatus.RUNNING)
    assert running.status is BrowserRunStatus.RUNNING

    first = store.consume_action_budget("tenant-a", run.run_id)
    second = store.consume_action_budget("tenant-a", run.run_id)
    assert first.actions_used == 1
    assert second.actions_used == 2

    with pytest.raises(RuntimeError, match="action budget exhausted"):
        store.consume_action_budget("tenant-a", run.run_id)

    events = store.list_events("tenant-a", run.run_id)
    assert [event.sequence for event in events] == list(range(1, 5))
    assert events[-1].payload == {"actions_used": 2, "max_actions": 2}


def test_approval_pause_resume_and_terminal_state(tmp_path) -> None:
    store = create_store(tmp_path)
    run = create_run(store)
    store.transition("tenant-a", run.run_id, BrowserRunStatus.RUNNING)
    paused = store.transition(
        "tenant-a", run.run_id, BrowserRunStatus.AWAITING_APPROVAL
    )
    assert paused.status is BrowserRunStatus.AWAITING_APPROVAL

    resumed = store.transition("tenant-a", run.run_id, BrowserRunStatus.RUNNING)
    assert resumed.status is BrowserRunStatus.RUNNING
    completed = store.transition("tenant-a", run.run_id, BrowserRunStatus.SUCCEEDED)
    assert completed.status is BrowserRunStatus.SUCCEEDED

    with pytest.raises(ValueError, match="terminal"):
        store.append_event("tenant-a", run.run_id, "late.event", {})
    with pytest.raises(ValueError, match="invalid browser run transition"):
        store.transition("tenant-a", run.run_id, BrowserRunStatus.RUNNING)


def test_tenant_cannot_transition_or_read_another_tenant_run(tmp_path) -> None:
    store = create_store(tmp_path)
    run = create_run(store)

    with pytest.raises(KeyError, match="not found"):
        store.transition("tenant-b", run.run_id, BrowserRunStatus.RUNNING)
    with pytest.raises(KeyError, match="not found"):
        store.append_event("tenant-b", run.run_id, "forged.event", {})
    assert store.list_events("tenant-b", run.run_id) == ()


def test_cancel_queued_run_and_request_cancel_running_run(tmp_path) -> None:
    store = create_store(tmp_path)
    queued = create_run(store)
    cancelled = store.request_cancel("tenant-a", queued.run_id)
    assert cancelled.status is BrowserRunStatus.CANCELLED
    assert cancelled.cancel_requested is True

    running = create_run(store)
    store.transition("tenant-a", running.run_id, BrowserRunStatus.RUNNING)
    requested = store.request_cancel("tenant-a", running.run_id)
    assert requested.status is BrowserRunStatus.RUNNING
    assert requested.cancel_requested is True

    with pytest.raises(RuntimeError, match="cancellation"):
        store.consume_action_budget("tenant-a", running.run_id)
    with pytest.raises(RuntimeError, match="cancellation"):
        store.transition("tenant-a", running.run_id, BrowserRunStatus.AWAITING_APPROVAL)


def test_duration_budget_is_checked_before_consuming_an_action(tmp_path) -> None:
    store = create_store(tmp_path)
    run = store.create_run(
        "tenant-a",
        "user-1",
        "web-research",
        "1.0.0",
        max_actions=5,
        max_duration_seconds=1,
    )
    store.transition("tenant-a", run.run_id, BrowserRunStatus.RUNNING)
    old = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    with sqlite3.connect(store.database) as connection:
        connection.execute(
            "UPDATE agentproof_browser_runs SET created_at = ? WHERE run_id = ?",
            (old, run.run_id),
        )

    with pytest.raises(RuntimeError, match="duration budget exhausted"):
        store.consume_action_budget("tenant-a", run.run_id)


def test_event_payload_validation_and_pagination(tmp_path) -> None:
    store = create_store(tmp_path)
    run = create_run(store)
    store.append_event("tenant-a", run.run_id, "page.read", {"chars": 10})
    store.append_event("tenant-a", run.run_id, "page.read", {"chars": 20})

    events = store.list_events("tenant-a", run.run_id, after_sequence=2, limit=1)
    assert len(events) == 1
    assert events[0].sequence == 3
    assert json.loads(events[0].payload_json) == {"chars": 20}

    with pytest.raises(ValueError, match="64 KiB"):
        store.append_event("tenant-a", run.run_id, "page.read", {"text": "x" * 70_000})
    with pytest.raises(ValueError, match="event_type"):
        store.append_event("tenant-a", run.run_id, "INVALID EVENT", {})
    with pytest.raises(ValueError, match="JSON-compatible"):
        store.append_event("tenant-a", run.run_id, "invalid.number", {"value": float("nan")})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_actions": 0},
        {"max_actions": True},
        {"max_duration_seconds": 86_401},
        {"max_page_chars": 0},
    ],
)
def test_create_run_rejects_invalid_budgets(tmp_path, kwargs) -> None:
    store = create_store(tmp_path)
    defaults = {
        "max_actions": 10,
        "max_duration_seconds": 100,
        "max_page_chars": 1000,
    }
    defaults.update(kwargs)
    with pytest.raises(ValueError):
        store.create_run(
            "tenant-a",
            "user-1",
            "web-research",
            "1.0.0",
            **defaults,
        )


def test_store_requires_file_backed_database() -> None:
    with pytest.raises(ValueError, match="file-backed"):
        SQLiteBrowserRunStore(":memory:")
