from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest

from agentproof.browser_queue import PostgresBrowserJobQueue

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="PostgreSQL integration DSN not configured")


def make_queue(
    dsn: str | None = DSN, *, enforce_worker_control: bool = False
) -> tuple[PostgresBrowserJobQueue, str]:
    assert dsn is not None
    table = f"agentproof_jobs_{uuid4().hex[:16]}"
    with psycopg.connect(dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                CREATE TABLE {table} (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (
                        status IN ('pending', 'leased', 'succeeded', 'dead')
                    ),
                    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                    max_attempts INTEGER NOT NULL CHECK (max_attempts > 0),
                    available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    lease_owner TEXT,
                    lease_token TEXT,
                    lease_expires_at TIMESTAMPTZ,
                    last_error TEXT,
                    job_kind TEXT NOT NULL DEFAULT 'run'
                        CHECK (job_kind IN ('run', 'resume')),
                    attempt_id TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    CHECK (
                        (job_kind = 'run' AND attempt_id IS NULL)
                        OR (job_kind = 'resume' AND attempt_id IS NOT NULL)
                    ),
                    CHECK (
                        (status = 'leased' AND lease_owner IS NOT NULL
                         AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
                        OR
                        (status <> 'leased' AND lease_owner IS NULL
                         AND lease_token IS NULL AND lease_expires_at IS NULL)
                    )
                )
                """
            )
            cursor.execute(
                f"CREATE UNIQUE INDEX {table}_run_unique_idx "
                f"ON {table} (tenant_id, run_id) WHERE job_kind = 'run'"
            )
            cursor.execute(
                f"CREATE UNIQUE INDEX {table}_resume_unique_idx "
                f"ON {table} (tenant_id, attempt_id) WHERE job_kind = 'resume'"
            )
            cursor.execute(
                f"CREATE INDEX {table}_claim_idx ON {table} (available_at, created_at) "
                "WHERE status = 'pending'"
            )
            cursor.execute(
                f"CREATE INDEX {table}_claim_kind_idx "
                f"ON {table} (job_kind, available_at, created_at) "
                "WHERE status = 'pending'"
            )
            cursor.execute(
                f"CREATE INDEX {table}_lease_idx ON {table} (lease_expires_at) "
                "WHERE status = 'leased'"
            )
    return PostgresBrowserJobQueue(
        dsn, table_name=table, enforce_worker_control=enforce_worker_control
    ), table


def test_queue_constructor_requires_migration_managed_table_without_creating_it() -> None:
    assert DSN is not None
    table = f"agentproof_missing_{uuid4().hex[:16]}"
    with pytest.raises(RuntimeError, match="apply the ordered AgentProof migrations"):
        PostgresBrowserJobQueue(DSN, table_name=table)

    with psycopg.connect(DSN) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass(%s)", (table,))
            assert cursor.fetchone()[0] is None


def drop_table(table: str) -> None:
    assert DSN is not None
    with psycopg.connect(DSN) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS {table} CASCADE")


def test_postgres_queue_claim_is_exclusive_across_workers() -> None:
    assert DSN is not None
    queue, table = make_queue()
    try:
        queue.enqueue("tenant-a", "run-1")
        queue.enqueue("tenant-a", "run-2")

        def claim(index: int):
            return queue.claim(f"worker-{index}")

        with ThreadPoolExecutor(max_workers=8) as executor:
            jobs = list(executor.map(claim, range(16)))

        claimed = [job for job in jobs if job is not None]
        assert len(claimed) == 2
        assert len({job.run_id for job in claimed}) == 2
        assert all(job.status == "leased" and job.attempts == 1 for job in claimed)
    finally:
        drop_table(table)


def test_postgres_queue_is_idempotent_and_tenant_scoped() -> None:
    assert DSN is not None
    queue, table = make_queue()
    try:
        first = queue.enqueue("tenant-a", "same-run")
        repeated = queue.enqueue("tenant-a", "same-run", max_attempts=9)
        assert repeated.job_id == first.job_id
        assert queue.get("tenant-b", "same-run") is None
        assert queue.enqueue("tenant-b", "same-run").job_id != first.job_id
    finally:
        drop_table(table)


def test_postgres_queue_fences_stale_workers_and_retries_to_dead_letter() -> None:
    assert DSN is not None
    queue, table = make_queue()
    try:
        queued = queue.enqueue("tenant-a", "run-retry", max_attempts=2)
        first = queue.claim("worker-old", lease_seconds=60)
        assert first is not None and first.job_id == queued.job_id
        assert not queue.acknowledge(first.job_id, "worker-other", first.lease_token or "")
        assert queue.fail(
            first.job_id, "worker-old", first.lease_token or "",
            error="temporary upstream failure", retryable=True, retry_delay_seconds=1,
        )
        with psycopg.connect(DSN) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE {table} SET available_at = NOW() - INTERVAL '1 second' "
                    "WHERE job_id = %s",
                    (first.job_id,),
                )
        second = queue.claim("worker-new")
        assert second is not None and second.attempts == 2
        assert not queue.heartbeat(
            second.job_id, "worker-old", first.lease_token or ""
        )
        assert queue.fail(
            second.job_id, "worker-new", second.lease_token or "",
            error="retry budget exhausted", retryable=True,
        )
        final = queue.get("tenant-a", "run-retry")
        assert final is not None and final.status == "dead"
        assert final.attempts == 2
    finally:
        drop_table(table)


def test_postgres_queue_reaps_expired_lease() -> None:
    assert DSN is not None
    queue, table = make_queue()
    try:
        queued = queue.enqueue("tenant-a", "run-expired", max_attempts=2)
        leased = queue.claim("worker-crashed", lease_seconds=60)
        assert leased is not None and leased.job_id == queued.job_id
        with psycopg.connect(DSN) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE {table} SET lease_expires_at = NOW() - INTERVAL '1 second' "
                    "WHERE job_id = %s",
                    (leased.job_id,),
                )
        assert queue.reap_expired(batch_size=1) == 1
        recovered = queue.get("tenant-a", "run-expired")
        assert recovered is not None
        assert recovered.status == "pending"
        assert recovered.lease_token is None
        assert queue.claim("worker-recovered") is not None
    finally:
        drop_table(table)

def test_postgres_queue_keeps_resume_attempts_distinct_and_idempotent() -> None:
    assert DSN is not None
    queue, table = make_queue()
    try:
        original = queue.enqueue("tenant-a", "same-run")
        resume = queue.enqueue_resume("tenant-a", "same-run", "attempt-1")
        duplicate = queue.enqueue_resume("tenant-a", "same-run", "attempt-1")
        second_resume = queue.enqueue_resume("tenant-a", "same-run", "attempt-2")

        assert original.job_id != resume.job_id
        assert duplicate.job_id == resume.job_id
        assert resume.job_kind == "resume"
        assert resume.attempt_id == "attempt-1"
        assert second_resume.job_id != resume.job_id
        assert queue.get("tenant-a", "same-run").job_kind == "run"  # type: ignore[union-attr]
        assert queue.get_resume("tenant-a", "attempt-1").job_id == resume.job_id  # type: ignore[union-attr]
        assert queue.get_resume("tenant-b", "attempt-1") is None

        # Dedicated worker pools must never lease the other executor's job kind.
        run_job = queue.claim("normal-worker", job_kind="run")
        resume_one = queue.claim("resume-worker", job_kind="resume")
        resume_two = queue.claim("resume-worker", job_kind="resume")

        assert run_job is not None and run_job.job_kind == "run"
        assert resume_one is not None and resume_one.job_kind == "resume"
        assert resume_two is not None and resume_two.job_kind == "resume"
        assert {resume_one.attempt_id, resume_two.attempt_id} == {
            "attempt-1", "attempt-2"
        }
        assert queue.claim("normal-worker", job_kind="run") is None
        assert queue.claim("resume-worker", job_kind="resume") is None
    finally:
        drop_table(table)



def test_postgres_queue_rejects_unknown_worker_pool_kind() -> None:
    assert DSN is not None
    queue, table = make_queue()
    try:
        with pytest.raises(ValueError, match="job_kind"):
            queue.claim("worker", job_kind="admin")  # type: ignore[arg-type]
    finally:
        drop_table(table)



def test_postgres_queue_reaps_expired_leases_in_bounded_batches() -> None:
    assert DSN is not None
    queue, table = make_queue()
    try:
        jobs = [
            queue.enqueue("tenant-a", f"run-batch-{index}", max_attempts=3)
            for index in range(3)
        ]
        leased = [queue.claim(f"worker-{index}", lease_seconds=60) for index in range(3)]
        assert all(job is not None for job in leased)
        with psycopg.connect(DSN) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE {table} SET lease_expires_at = "
                    "NOW() - INTERVAL '1 second' WHERE status = 'leased'"
                )

        assert queue.reap_expired(batch_size=2) == 2
        remaining = queue.reap_expired(batch_size=2)
        assert remaining == 1
        assert queue.reap_expired(batch_size=2) == 0
        recovered = [queue.get("tenant-a", job.run_id) for job in jobs]
        assert all(job is not None and job.status == "pending" for job in recovered)
        assert all(job is not None and job.lease_token is None for job in recovered)
    finally:
        drop_table(table)


def test_postgres_queue_reaper_rejects_invalid_batch_size() -> None:
    assert DSN is not None
    queue, table = make_queue()
    try:
        for invalid in (0, -1, 10_001, True, 1.5):
            with pytest.raises(ValueError, match="batch_size"):
                queue.reap_expired(batch_size=invalid)  # type: ignore[arg-type]
    finally:
        drop_table(table)



def test_postgres_queue_concurrent_reapers_partition_expired_leases() -> None:
    assert DSN is not None
    queue, table = make_queue()
    try:
        for index in range(20):
            queue.enqueue("tenant-a", f"run-concurrent-reap-{index}", max_attempts=3)
        leased = [
            queue.claim(f"worker-{index}", lease_seconds=60) for index in range(20)
        ]
        assert all(job is not None for job in leased)
        with psycopg.connect(DSN) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE {table} SET lease_expires_at = "
                    "NOW() - INTERVAL '1 second' WHERE status = 'leased'"
                )

        with ThreadPoolExecutor(max_workers=2) as executor:
            recovered_counts = list(
                executor.map(lambda _: queue.reap_expired(batch_size=10), range(2))
            )
        assert sum(recovered_counts) == 20
        assert all(0 <= count <= 10 for count in recovered_counts)
        assert queue.reap_expired(batch_size=10) == 0
    finally:
        drop_table(table)


def test_postgres_queue_reaper_dead_letters_exhausted_jobs() -> None:
    assert DSN is not None
    queue, table = make_queue()
    try:
        queued = queue.enqueue("tenant-a", "run-exhausted", max_attempts=1)
        leased = queue.claim("worker-exhausted", lease_seconds=60)
        assert leased is not None and leased.job_id == queued.job_id
        with psycopg.connect(DSN) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE {table} SET lease_expires_at = "
                    "NOW() - INTERVAL '1 second' WHERE job_id = %s",
                    (leased.job_id,),
                )
        assert queue.reap_expired(batch_size=1) == 1
        recovered = queue.get("tenant-a", "run-exhausted")
        assert recovered is not None
        assert recovered.status == "dead"
        assert recovered.last_error == "worker_lease_expired"
        assert recovered.lease_token is None
    finally:
        drop_table(table)



def test_postgres_queue_concurrent_worker_pools_claim_only_their_job_kind() -> None:
    assert DSN is not None
    queue, table = make_queue()
    try:
        for index in range(5):
            queue.enqueue("tenant-a", f"run-pool-{index}")
            queue.enqueue_resume("tenant-a", f"run-pool-{index}", f"attempt-{index}")

        requests = [
            ("run", index) for index in range(8)
        ] + [
            ("resume", index) for index in range(8)
        ]

        def claim(request: tuple[str, int]):
            kind, index = request
            return queue.claim(
                f"{kind}-worker-{index}", job_kind=kind  # type: ignore[arg-type]
            )

        with ThreadPoolExecutor(max_workers=8) as executor:
            claimed = [job for job in executor.map(claim, requests) if job is not None]

        assert len(claimed) == 10
        assert len({job.job_id for job in claimed}) == 10
        assert sum(job.job_kind == "run" for job in claimed) == 5
        assert sum(job.job_kind == "resume" for job in claimed) == 5
    finally:
        drop_table(table)



def test_controlled_queue_fences_claims_and_heartbeats_by_epoch() -> None:
    from psycopg.conninfo import make_conninfo

    assert DSN is not None
    schema = f"agentproof_queue_control_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """CREATE TABLE agentproof_worker_control (
                        control_id SMALLINT PRIMARY KEY CHECK (control_id = 1),
                        enabled BOOLEAN NOT NULL,
                        epoch BIGINT NOT NULL
                    )"""
                )
                cursor.execute(
                    "INSERT INTO agentproof_worker_control VALUES (1, TRUE, 1)"
                )
        queue, _table = make_queue(scoped_dsn, enforce_worker_control=True)
        first = queue.enqueue("tenant-a", "run-before-pause")
        queue.enqueue("tenant-a", "run-after-resume")
        claimed = queue.claim("worker-a", lease_seconds=30)
        assert claimed is not None and claimed.job_id == first.job_id
        assert claimed.lease_token is not None

        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE agentproof_worker_control SET enabled = FALSE, epoch = 2 WHERE control_id = 1"
                )
        # A completed executor cannot commit success after the pause.
        assert not queue.acknowledge(
            claimed.job_id, "worker-a", claimed.lease_token
        )
        assert not queue.heartbeat(
            claimed.job_id, "worker-a", claimed.lease_token, lease_seconds=30
        )
        # Even an accidentally retryable failure from this stale lease is terminal.
        assert queue.fail(
            claimed.job_id, "worker-a", claimed.lease_token,
            error="stale_worker_failure", retryable=True,
        )
        fenced = queue.get("tenant-a", "run-before-pause")
        assert fenced is not None and fenced.status == "dead"
        assert queue.claim("worker-b", lease_seconds=30) is None

        # A pause/resume transition still invalidates a lease from the old epoch.
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE agentproof_worker_control SET enabled = TRUE, epoch = 3 WHERE control_id = 1"
                )
        next_job = queue.claim("worker-b", lease_seconds=30)
        assert next_job is not None and next_job.run_id == "run-after-resume"
        assert next_job.lease_token is not None
        assert queue.heartbeat(
            next_job.job_id, "worker-b", next_job.lease_token, lease_seconds=30
        )
        assert not queue.heartbeat(
            claimed.job_id, "worker-a", claimed.lease_token, lease_seconds=30
        )
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')



def test_postgres_queue_dead_letters_expired_leases_when_requeue_is_disabled() -> None:
    assert DSN is not None
    queue, table = make_queue()
    safe_queue = PostgresBrowserJobQueue(
        DSN, table_name=table, requeue_expired_leases=False
    )
    try:
        queued = safe_queue.enqueue("tenant-a", "run-no-blind-retry", max_attempts=5)
        leased = safe_queue.claim("worker-crashed", lease_seconds=60)
        assert leased is not None and leased.job_id == queued.job_id
        with psycopg.connect(DSN) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE {table} SET lease_expires_at = NOW() - INTERVAL '1 second' "
                    "WHERE job_id = %s",
                    (leased.job_id,),
                )
        assert safe_queue.reap_expired(batch_size=1) == 1
        recovered = safe_queue.get("tenant-a", "run-no-blind-retry")
        assert recovered is not None
        assert recovered.status == "dead"
        assert recovered.last_error == "worker_lease_expired_no_retry"
        assert recovered.attempts == 1
        assert safe_queue.claim("worker-restarted") is None
    finally:
        drop_table(table)



def test_durable_pause_cancels_active_executor_at_heartbeat_boundary() -> None:
    import asyncio

    from psycopg.conninfo import make_conninfo

    from agentproof.distributed_worker import LeasedBrowserWorker

    assert DSN is not None
    schema = f"agentproof_active_pause_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """CREATE TABLE agentproof_worker_control (
                        control_id SMALLINT PRIMARY KEY CHECK (control_id = 1),
                        enabled BOOLEAN NOT NULL,
                        epoch BIGINT NOT NULL
                    )"""
                )
                cursor.execute(
                    "INSERT INTO agentproof_worker_control VALUES (1, TRUE, 1)"
                )
        queue, _table = make_queue(scoped_dsn, enforce_worker_control=True)
        queue.enqueue("tenant-a", "active-run")
        worker = LeasedBrowserWorker(
            queue,
            worker_id="worker-active",
            lease_seconds=30,
            heartbeat_interval_seconds=0.02,
        )
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def executor(_job):
            started.set()
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def pause_control() -> None:
            with psycopg.connect(scoped_dsn) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE agentproof_worker_control "
                        "SET enabled = FALSE, epoch = 2 WHERE control_id = 1"
                    )

        async def scenario():
            task = asyncio.create_task(worker.run_once(executor))
            await asyncio.wait_for(started.wait(), timeout=2)
            await asyncio.to_thread(pause_control_sync)
            return await asyncio.wait_for(task, timeout=3)

        def pause_control_sync() -> None:
            with psycopg.connect(scoped_dsn) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE agentproof_worker_control "
                        "SET enabled = FALSE, epoch = 2 WHERE control_id = 1"
                    )

        outcome = asyncio.run(scenario())

        assert outcome.status == "lease_lost"
        assert cancelled.is_set()
        final = queue.get("tenant-a", "active-run")
        assert final is not None and final.status == "dead"
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'
                )
