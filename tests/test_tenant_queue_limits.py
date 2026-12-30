from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest

from agentproof.browser_queue import (
    PostgresBrowserJobQueue,
    TenantQueueLimitExceeded,
)

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(DSN is None, reason="PostgreSQL integration DSN not configured")


def make_queue() -> tuple[PostgresBrowserJobQueue, str]:
    assert DSN is not None
    table = f"agentproof_quota_{uuid4().hex[:16]}"
    return PostgresBrowserJobQueue(DSN, table_name=table), table


def drop_table(table: str) -> None:
    assert DSN is not None
    with psycopg.connect(DSN) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS {table} CASCADE")


def active_count(table: str, tenant_id: str) -> int:
    assert DSN is not None
    with psycopg.connect(DSN) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM {table} "
                "WHERE tenant_id = %s AND status IN ('pending', 'leased')",
                (tenant_id,),
            )
            return int(cursor.fetchone()[0])


def test_tenant_limit_counts_pending_and_leased_jobs_and_is_tenant_scoped() -> None:
    queue, table = make_queue()
    try:
        first = queue.enqueue("tenant-a", "run-1", tenant_max_active=2)
        queue.enqueue("tenant-a", "run-2", tenant_max_active=2)
        claimed = queue.claim("worker", job_kind="run")
        assert claimed is not None
        assert claimed.job_id == first.job_id

        with pytest.raises(TenantQueueLimitExceeded):
            queue.enqueue("tenant-a", "run-3", tenant_max_active=2)

        independent = queue.enqueue("tenant-b", "run-1", tenant_max_active=1)
        assert independent.tenant_id == "tenant-b"

        duplicate = queue.enqueue("tenant-a", "run-1", tenant_max_active=2)
        assert duplicate.job_id == first.job_id
    finally:
        drop_table(table)


def test_tenant_limit_is_shared_by_run_and_resume_jobs() -> None:
    queue, table = make_queue()
    try:
        queue.enqueue("tenant-a", "run-1", tenant_max_active=2)
        queue.enqueue_resume(
            "tenant-a", "run-2", "approval-attempt-1", tenant_max_active=2
        )
        with pytest.raises(TenantQueueLimitExceeded):
            queue.enqueue("tenant-a", "run-3", tenant_max_active=2)
    finally:
        drop_table(table)


def test_concurrent_admissions_cannot_exceed_tenant_limit() -> None:
    queue, table = make_queue()
    try:
        def submit(index: int) -> bool:
            try:
                queue.enqueue("tenant-race", f"run-{index}", tenant_max_active=3)
            except TenantQueueLimitExceeded:
                return False
            return True

        with ThreadPoolExecutor(max_workers=8) as pool:
            admitted = list(pool.map(submit, range(8)))

        assert sum(admitted) == 3
        assert active_count(table, "tenant-race") == 3
    finally:
        drop_table(table)


def test_concurrent_idempotent_retries_return_one_job_at_quota_ceiling() -> None:
    queue, table = make_queue()
    try:
        queue.enqueue("tenant-retry", "same-run", tenant_max_active=1)
        with ThreadPoolExecutor(max_workers=8) as pool:
            jobs = list(
                pool.map(
                    lambda _: queue.enqueue(
                        "tenant-retry", "same-run", tenant_max_active=1
                    ),
                    range(8),
                )
            )
        assert len({job.job_id for job in jobs}) == 1
        assert active_count(table, "tenant-retry") == 1
    finally:
        drop_table(table)


@pytest.mark.parametrize("limit", [0, -1, True, 100_001, 1.5])
def test_invalid_tenant_limit_is_rejected(limit: object) -> None:
    with pytest.raises(ValueError, match="tenant_max_active"):
        PostgresBrowserJobQueue._validate_tenant_limit(limit)  # type: ignore[arg-type]
