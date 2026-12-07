from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from agentproof.browser_job_worker import LeasedBrowserJobWorker
from agentproof.browser_queue import BrowserJob


def make_job() -> BrowserJob:
    return BrowserJob(
        job_id="job-1", tenant_id="tenant-a", run_id="run-1",
        status="leased", attempts=1, max_attempts=3,
        available_at=datetime.now(UTC), lease_owner="worker-a",
        lease_token="lease-secret", lease_expires_at=datetime.now(UTC),
        last_error=None,
    )


class FakeQueue:
    def __init__(self, *, heartbeat_result: bool = True, ack_result: bool = True) -> None:
        self.job = make_job()
        self.heartbeat_result = heartbeat_result
        self.ack_result = ack_result
        self.calls: list[tuple[Any, ...]] = []

    def claim(self, worker_id: str, *, lease_seconds: int = 60):
        self.calls.append(("claim", worker_id, lease_seconds))
        return self.job

    def heartbeat(self, job_id: str, worker_id: str, lease_token: str, *, lease_seconds: int = 60):
        self.calls.append(("heartbeat", job_id, worker_id, lease_token, lease_seconds))
        return self.heartbeat_result

    def acknowledge(self, job_id: str, worker_id: str, lease_token: str):
        self.calls.append(("acknowledge", job_id, worker_id, lease_token))
        return self.ack_result

    def fail(self, job_id: str, worker_id: str, lease_token: str, *, error: str,
             retryable: bool = True, retry_delay_seconds: int = 5):
        self.calls.append(("fail", job_id, worker_id, lease_token, error, retryable, retry_delay_seconds))
        return True


def test_worker_claims_handles_and_acknowledges_job() -> None:
    queue = FakeQueue()
    handled: list[str] = []

    async def handler(job: BrowserJob) -> None:
        handled.append(job.run_id)

    worker = LeasedBrowserJobWorker(
        queue, handler, worker_id="worker-a", lease_seconds=6,
        heartbeat_interval_seconds=1,
    )
    result = asyncio.run(worker.run_once())

    assert result.status == "succeeded"
    assert handled == ["run-1"]
    assert queue.calls[-1][0] == "acknowledge"


def test_worker_does_not_acknowledge_when_lease_was_lost() -> None:
    queue = FakeQueue(ack_result=False)

    async def handler(_job: BrowserJob) -> None:
        return None

    worker = LeasedBrowserJobWorker(
        queue, handler, worker_id="worker-a", lease_seconds=6,
        heartbeat_interval_seconds=1,
    )
    result = asyncio.run(worker.run_once())

    assert result.status == "lease_lost"


def test_worker_fails_closed_and_does_not_retry_unknown_errors() -> None:
    queue = FakeQueue()

    async def handler(_job: BrowserJob) -> None:
        raise RuntimeError("sensitive exception details")

    worker = LeasedBrowserJobWorker(
        queue, handler, worker_id="worker-a", lease_seconds=6,
        heartbeat_interval_seconds=1,
    )
    result = asyncio.run(worker.run_once())

    assert result.status == "failed"
    failure = next(call for call in queue.calls if call[0] == "fail")
    assert failure[4:] == ("RuntimeError", False, 5)


def test_worker_only_retries_explicitly_classified_transient_errors() -> None:
    queue = FakeQueue()

    async def handler(_job: BrowserJob) -> None:
        raise TimeoutError("upstream timeout")

    worker = LeasedBrowserJobWorker(
        queue, handler, worker_id="worker-a", lease_seconds=6,
        heartbeat_interval_seconds=1,
        is_retryable=lambda exc: isinstance(exc, TimeoutError),
    )
    result = asyncio.run(worker.run_once())

    assert result.status == "retry_scheduled"


def test_worker_rejects_unsafe_heartbeat_configuration() -> None:
    async def handler(_job: BrowserJob) -> None:
        return None

    try:
        LeasedBrowserJobWorker(
            FakeQueue(), handler, worker_id="worker-a", lease_seconds=5,
            heartbeat_interval_seconds=5,
        )
    except ValueError as exc:
        assert "shorter than the lease" in str(exc)
    else:
        raise AssertionError("invalid heartbeat interval was accepted")
