from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from agentproof.worker_control import PostgresWorkerControlStore

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="PostgreSQL integration DSN not configured")


def test_worker_control_state_is_durable_audited_and_epoch_fenced() -> None:
    assert DSN is not None
    schema = f"agentproof_worker_control_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    migration = (
        Path(__file__).parents[1] / "migrations" / "0016_worker_control_state.sql"
    ).read_text(encoding="utf-8")
    try:
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(migration)
                cursor.execute(migration)
        store = PostgresWorkerControlStore(scoped_dsn)
        initial = store.read_state()
        assert initial.enabled is True
        assert initial.epoch == 1

        paused = store.set_enabled(
            False, actor_id="platform-admin-1", reason="incident response"
        )
        assert paused.enabled is False
        assert paused.epoch == 2
        assert paused.updated_by == "platform-admin-1"

        # Idempotent repeats do not advance the control epoch.
        unchanged = store.set_enabled(
            False, actor_id="platform-admin-1", reason="duplicate request"
        )
        assert unchanged.epoch == 2

        resumed = store.set_enabled(
            True, actor_id="platform-admin-1", reason="incident resolved"
        )
        assert resumed.enabled is True
        assert resumed.epoch == 3
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT epoch, enabled, actor_id FROM agentproof_worker_control_events ORDER BY epoch"
                )
                assert cursor.fetchall() == [
                    (1, True, "system"),
                    (2, False, "platform-admin-1"),
                    (3, True, "platform-admin-1"),
                ]
                with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
                    cursor.execute(
                        "UPDATE agentproof_worker_control_events SET reason='tampered' WHERE epoch=2"
                    )

        # Concurrent state changes serialize on the singleton row; each
        # accepted transition receives a unique, monotonic epoch.
        barrier = Barrier(2)

        def transition(value: bool) -> int:
            barrier.wait(timeout=5)
            return store.set_enabled(
                value, actor_id="platform-admin-2", reason="concurrency test"
            ).epoch

        with ThreadPoolExecutor(max_workers=2) as pool:
            epochs = list(pool.map(transition, (False, True)))
        assert len(set(epochs)) in (1, 2)
        final = store.read_state()
        assert final.epoch >= 3
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT epoch, enabled, actor_id FROM "
                    "agentproof_worker_control_events ORDER BY epoch"
                )
                events = cursor.fetchall()
        assert [event[0] for event in events] == list(
            range(1, final.epoch + 1)
        )
        assert events[-1][1] is final.enabled
        assert events[-1][2] in {"platform-admin-1", "platform-admin-2"}
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
