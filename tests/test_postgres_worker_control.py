from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from agentproof.browser_queue import PostgresBrowserJobQueue
from agentproof.postgres_worker_control import (
    PostgresWorkerControlStore,
    WorkerControlConflict,
)

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
ROOT = Path(__file__).parents[1]
MIGRATIONS = (
    ROOT / "migrations" / "0001_browser_control_plane.sql",
    ROOT / "migrations" / "0006_attempt_aware_browser_jobs.sql",
    ROOT / "migrations" / "0016_durable_worker_control.sql",
)


def test_worker_control_disable_is_atomic_audited_and_never_requeues_leases() -> None:
    if DSN is None:
        pytest.skip("PostgreSQL integration DSN not configured")
    schema = f"agentproof_worker_control_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                for migration in MIGRATIONS:
                    cursor.execute(migration.read_text(encoding="utf-8"))
                    cursor.execute(migration.read_text(encoding="utf-8"))

        store = PostgresWorkerControlStore(scoped_dsn)
        initial = store.read_state()
        assert initial.enabled is True
        assert initial.epoch == 1

        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO agentproof_browser_jobs (
                        job_id, tenant_id, run_id, status, attempts, max_attempts,
                        lease_owner, lease_token, lease_expires_at
                    ) VALUES (
                        'job-in-flight', 'tenant-a', 'run-a', 'leased', 1, 3,
                        'worker-a', 'lease-secret', NOW() + INTERVAL '1 minute'
                    )
                    """
                )

        disabled = store.set_enabled(
            False,
            actor="platform-operator",
            reason="incident response",
            expected_epoch=initial.epoch,
        )
        assert disabled.enabled is False
        assert disabled.epoch == initial.epoch + 1
        assert disabled.updated_by == "platform-operator"

        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT status, lease_owner, lease_token, lease_expires_at, last_error
                    FROM agentproof_browser_jobs WHERE job_id = 'job-in-flight'
                    """
                )
                job = cursor.fetchone()
                assert job == (
                    "dead", None, None, None, "worker_control_disabled"
                )
                cursor.execute(
                    """
                    SELECT epoch, enabled, reason, actor
                    FROM agentproof_worker_control_events ORDER BY epoch
                    """
                )
                events = cursor.fetchall()
                assert events == [
                    (disabled.epoch, False, "incident response", "platform-operator")
                ]

        with pytest.raises(WorkerControlConflict, match="epoch changed"):
            store.set_enabled(
                True,
                actor="stale-operator",
                reason="stale request",
                expected_epoch=initial.epoch,
            )

        enabled = store.set_enabled(
            True,
            actor="platform-operator",
            reason="incident resolved",
            expected_epoch=disabled.epoch,
        )
        assert enabled.enabled is True
        assert enabled.epoch == disabled.epoch + 1

        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT status FROM agentproof_browser_jobs WHERE job_id = 'job-in-flight'"
                )
                assert cursor.fetchone() == ("dead",)
                cursor.execute(
                    "SELECT COUNT(*) FROM agentproof_worker_control_events"
                )
                assert cursor.fetchone() == (2,)
                with pytest.raises(psycopg.Error, match="append-only"):
                    cursor.execute(
                        "UPDATE agentproof_worker_control_events SET actor = 'tampered'"
                    )
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_worker_control_validates_inputs_before_database_access() -> None:
    for invalid in ("", " "):
        with pytest.raises(ValueError, match="dsn"):
            PostgresWorkerControlStore(invalid)
    with pytest.raises(ValueError, match="actor"):
        PostgresWorkerControlStore._validate_actor("")
    with pytest.raises(ValueError, match="reason"):
        PostgresWorkerControlStore._validate_reason("x" * 501)


def test_postgres_queue_claim_is_atomically_gated_by_worker_control() -> None:
    if DSN is None:
        pytest.skip("PostgreSQL integration DSN not configured")
    schema = f"agentproof_worker_claim_gate_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                for migration in MIGRATIONS:
                    cursor.execute(migration.read_text(encoding="utf-8"))
        store = PostgresWorkerControlStore(scoped_dsn)
        queue = PostgresBrowserJobQueue(
            scoped_dsn, worker_control_table="agentproof_worker_control"
        )
        queued = queue.enqueue("tenant-a", "run-gated")
        state = store.read_state()
        disabled = store.set_enabled(
            False,
            actor="platform-operator",
            reason="pause before claim",
            expected_epoch=state.epoch,
        )
        assert queue.claim("worker-a") is None

        enabled = store.set_enabled(
            True,
            actor="platform-operator",
            reason="resume admission",
            expected_epoch=disabled.epoch,
        )
        claimed = queue.claim("worker-a")
        assert claimed is not None
        assert claimed.job_id == queued.job_id
        assert claimed.status == "leased"
        assert enabled.epoch > disabled.epoch
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
