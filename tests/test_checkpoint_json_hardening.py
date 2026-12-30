from __future__ import annotations

from datetime import UTC, datetime

import pytest

from agentproof.postgres_workflow_checkpoints import (
    MAX_CHECKPOINT_DEPTH,
    PostgresWorkflowCheckpointStore,
)


def test_checkpoint_state_canonicalization_is_order_independent() -> None:
    first = PostgresWorkflowCheckpointStore._state(
        {"cursor": {"step": 3, "digest": "a" * 64}, "labels": ["safe", "read"]}
    )
    second = PostgresWorkflowCheckpointStore._state(
        {"labels": ["safe", "read"], "cursor": {"digest": "a" * 64, "step": 3}}
    )

    assert first == second


@pytest.mark.parametrize(
    "state",
    [
        {1: "numeric-key"},
        {"nested": {False: "boolean-key"}},
        {"tuple": (1, 2)},
        {"nan": float("nan")},
        {"infinity": float("inf")},
        {"invalid_unicode": "\ud800"},
    ],
)
def test_checkpoint_state_rejects_ambiguous_or_non_json_values(state) -> None:
    with pytest.raises(ValueError):
        PostgresWorkflowCheckpointStore._state(state)


def test_checkpoint_state_rejects_circular_references() -> None:
    state: dict[str, object] = {}
    state["self"] = state

    with pytest.raises(ValueError, match="circular"):
        PostgresWorkflowCheckpointStore._state(state)


def test_checkpoint_state_rejects_excessive_nesting() -> None:
    state: object = "leaf"
    for _ in range(MAX_CHECKPOINT_DEPTH + 2):
        state = {"nested": state}

    with pytest.raises(ValueError, match="nesting depth"):
        PostgresWorkflowCheckpointStore._state(state)


def test_checkpoint_row_digest_is_verified_against_canonical_strict_json() -> None:
    state = {"safe": True, "step": 4}
    encoded, digest = PostgresWorkflowCheckpointStore._state(state)
    row = (
        "tenant-a",
        "run-a",
        1,
        "step.completed",
        {"safe": True, "step": 4},
        digest,
        "checkpoint-1",
        datetime.now(UTC),
    )

    saved = PostgresWorkflowCheckpointStore._from_row(row)

    assert saved.state == {"safe": True, "step": 4}
    assert saved.state_digest == digest
    assert encoded == '{"safe":true,"step":4}'


def test_checkpoint_row_rejects_digest_mismatch() -> None:
    row = (
        "tenant-a",
        "run-a",
        1,
        "step.completed",
        {"step": 4},
        "0" * 64,
        "checkpoint-1",
        datetime.now(UTC),
    )

    with pytest.raises(ValueError, match="digest verification"):
        PostgresWorkflowCheckpointStore._from_row(row)
