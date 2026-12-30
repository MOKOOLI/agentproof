from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from agentproof.postgres_browser_runs import PostgresBrowserRunStore
from agentproof.postgres_workflow_checkpoints import (
    CheckpointConflict,
    CheckpointIdempotencyConflict,
    PostgresWorkflowCheckpointStore,
)

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="PostgreSQL integration DSN not configured")


def _stores():
    assert DSN is not None
    schema = f"agentproof_checkpoint_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    migration_dir = Path(__file__).parents[1] / "migrations"
    with psycopg.connect(scoped_dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute((migration_dir / "0001_browser_control_plane.sql").read_text())
            cursor.execute((migration_dir / "0012_browser_workflow_checkpoints.sql").read_text())
            cursor.execute((migration_dir / "0012_browser_workflow_checkpoints.sql").read_text())
    run_store = PostgresBrowserRunStore(scoped_dsn)
    run = run_store.create_run("tenant-a", "user-a", "research", "1.0.0")
    checkpoint_store = PostgresWorkflowCheckpointStore(run_store)
    return schema, checkpoint_store, run


def _drop_schema(schema: str) -> None:
    assert DSN is not None
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_checkpoint_store_is_immutable_idempotent_and_tenant_scoped() -> None:
    schema, store, run = _stores()
    try:
        first = store.save(
            "tenant-a", run.run_id, "plan.accepted",
            {"step": 0, "plan_digest": "a" * 64},
            expected_sequence=0, idempotency_key="checkpoint-0",
        )
        assert first.sequence == 1
        replay = store.save(
            "tenant-a", run.run_id, "plan.accepted",
            {"plan_digest": "a" * 64, "step": 0},
            expected_sequence=0, idempotency_key="checkpoint-0",
        )
        assert replay == first
        second = store.save(
            "tenant-a", run.run_id, "step.completed",
            {"step": 1, "evidence_digest": "b" * 64},
            expected_sequence=1, idempotency_key="checkpoint-1",
        )
        assert second.sequence == 2
        assert store.latest("tenant-a", run.run_id) == second
        assert store.list_after("tenant-a", run.run_id, after_sequence=1) == (second,)
        assert store.latest("tenant-b", run.run_id) is None
        assert store.list_after("tenant-b", run.run_id) == ()
        with pytest.raises(CheckpointConflict):
            store.save(
                "tenant-a", run.run_id, "stale",
                {"step": 3}, expected_sequence=1, idempotency_key="checkpoint-stale",
            )
        with pytest.raises(CheckpointIdempotencyConflict):
            store.save(
                "tenant-a", run.run_id, "plan.accepted",
                {"step": 99}, expected_sequence=0, idempotency_key="checkpoint-0",
            )
    finally:
        _drop_schema(schema)


def test_checkpoint_compare_and_swap_serializes_concurrent_writers() -> None:
    schema, store, run = _stores()
    try:
        def write(index: int):
            return store.save(
                "tenant-a", run.run_id, f"step.{index}",
                {"step": index}, expected_sequence=0, idempotency_key=f"parallel-{index}",
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(write, index) for index in range(8)]
        outcomes = []
        for future in futures:
            try:
                outcomes.append(future.result())
            except CheckpointConflict:
                outcomes.append(None)
        assert sum(item is not None for item in outcomes) == 1
        assert store.latest("tenant-a", run.run_id).sequence == 1
    finally:
        _drop_schema(schema)


def test_checkpoint_rejects_unsafe_or_unbounded_payloads() -> None:
    schema, store, run = _stores()
    try:
        for bad in ({"nan": float("nan")}, {"bad": object()}, {"page": "x" * 70_000}):
            with pytest.raises(ValueError):
                store.save(
                    "tenant-a", run.run_id, "invalid",
                    bad, expected_sequence=0, idempotency_key="invalid",
                )
        with pytest.raises(ValueError):
            store.save(
                "tenant-a", run.run_id, "UpperCase",
                {"step": 1}, expected_sequence=0, idempotency_key="invalid-key",
            )
    finally:
        _drop_schema(schema)


def test_checkpoint_rows_are_immutable_at_database_boundary() -> None:
    schema, store, run = _stores()
    try:
        saved = store.save(
            "tenant-a", run.run_id, "step.started",
            {"step": 1}, expected_sequence=0, idempotency_key="immutable-1",
        )
        with store.run_store._tenant_connection("tenant-a") as connection:
            with connection.cursor() as cursor:
                with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
                    cursor.execute(
                        "UPDATE agentproof_workflow_checkpoints "
                        "SET checkpoint_key = %s WHERE tenant_id = %s AND run_id = %s",
                        ("step.rewritten", "tenant-a", run.run_id),
                    )
            connection.rollback()
        with store.run_store._tenant_connection("tenant-a") as connection:
            with connection.cursor() as cursor:
                with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
                    cursor.execute(
                        "DELETE FROM agentproof_workflow_checkpoints "
                        "WHERE tenant_id = %s AND run_id = %s",
                        ("tenant-a", run.run_id),
                    )
            connection.rollback()
        assert store.latest("tenant-a", run.run_id) == saved
    finally:
        _drop_schema(schema)
