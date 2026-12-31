from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from agentproof.browser_queue import BrowserJob
from agentproof.distributed_worker import LeasedBrowserWorker


class FakeQueue:
    def __init__(
        self, *, heartbeat_ok: bool = True, acknowledge_ok: bool = True
    ) -> None:
        self.heartbeat_ok = heartbeat_ok
        self.acknowledge_ok = acknowledge_ok
        self.job = BrowserJob(
            job_id="job-1",
            tenant_id="tenant-a",
            run_id="run-1",
            status="leased",
            attempts=1,
            max_attempts=3,
            available_at=datetime.now(UTC),
            lease_owner="worker-a",
            lease_token="lease-token",
            lease_expires_at=datetime.now(UTC),
            last_error=None,
        )
        self.heartbeats = 0
        self.acknowledged = False
        self.failed: dict[str, object] | None = None
        self.claimed_kind: str | None = None

    def claim(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        job_kind: str | None = None,
    ) -> BrowserJob:
        assert worker_id == "worker-a"
        self.claimed_kind = job_kind
        return self.job

    def heartbeat(
        self, job_id: str, worker_id: str, lease_token: str, *,
        lease_seconds: int = 60,
    ) -> bool:
        self.heartbeats += 1
        return self.heartbeat_ok

    def acknowledge(self, job_id: str, worker_id: str, lease_token: str) -> bool:
        self.acknowledged = True
        return self.acknowledge_ok

    def fail(
        self, job_id: str, worker_id: str, lease_token: str, *,
        error: str, retryable: bool = True, retry_delay_seconds: int = 5,
    ) -> bool:
        self.failed = {"error": error, "retryable": retryable}
        return True


def test_distributed_worker_acknowledges_only_after_executor_completes() -> None:
    queue = FakeQueue()
    worker = LeasedBrowserWorker(
        queue, worker_id="worker-a", lease_seconds=3,
        heartbeat_interval_seconds=0.05,
    )
    observed: list[str] = []

    async def execute(job: BrowserJob) -> None:
        observed.append(job.run_id)

    result = asyncio.run(worker.run_once(execute))
    assert result.status == "succeeded"
    assert observed == ["run-1"]
    assert queue.acknowledged
    assert queue.failed is None


def test_distributed_worker_does_not_retry_unknown_executor_failure() -> None:
    queue = FakeQueue()
    worker = LeasedBrowserWorker(queue, worker_id="worker-a", lease_seconds=3)

    async def execute(_job: BrowserJob) -> None:
        raise RuntimeError("sensitive details must not enter queue")

    result = asyncio.run(worker.run_once(execute))
    assert result.status == "dead_lettered"
    assert result.error_code == "RuntimeError"
    assert queue.failed == {"error": "RuntimeError", "retryable": False}
    assert not queue.acknowledged


def test_distributed_worker_retries_only_when_classifier_allows_it() -> None:
    queue = FakeQueue()
    worker = LeasedBrowserWorker(
        queue,
        worker_id="worker-a",
        lease_seconds=3,
        retry_classifier=lambda exc: isinstance(exc, ConnectionError),
    )

    async def execute(_job: BrowserJob) -> None:
        raise ConnectionError("temporary preflight failure")

    result = asyncio.run(worker.run_once(execute))
    assert result.status == "retry_scheduled"
    assert queue.failed == {"error": "ConnectionError", "retryable": True}


def test_distributed_worker_cancels_execution_when_lease_is_lost() -> None:
    queue = FakeQueue(heartbeat_ok=False)
    worker = LeasedBrowserWorker(
        queue,
        worker_id="worker-a",
        lease_seconds=3,
        heartbeat_interval_seconds=0.01,
    )
    cancelled = asyncio.Event()

    async def execute(_job: BrowserJob) -> None:
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    result = asyncio.run(worker.run_once(execute))
    assert result.status == "lease_lost"
    assert cancelled.is_set()
    assert not queue.acknowledged
    assert queue.failed == {"error": "worker_lease_fenced", "retryable": False}


def test_distributed_worker_cancels_execution_when_heartbeat_authority_errors() -> None:
    class UnavailableQueue(FakeQueue):
        def heartbeat(
            self, job_id: str, worker_id: str, lease_token: str, *,
            lease_seconds: int = 60,
        ) -> bool:
            raise ConnectionError("database temporarily unavailable")

    queue = UnavailableQueue()
    worker = LeasedBrowserWorker(
        queue, worker_id="worker-a", lease_seconds=3,
        heartbeat_interval_seconds=0.01,
    )
    cancelled = asyncio.Event()

    async def execute(_job: BrowserJob) -> None:
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    result = asyncio.run(worker.run_once(execute))
    assert result.status == "lease_lost"
    assert result.error_code == "lease_fenced"
    assert cancelled.is_set()
    assert not queue.acknowledged
    assert queue.failed == {"error": "worker_lease_fenced", "retryable": False}


def test_distributed_worker_validates_heartbeat_and_lease_configuration() -> None:
    queue = FakeQueue()
    try:
        LeasedBrowserWorker(queue, worker_id="worker-a", lease_seconds=2)
    except ValueError as exc:
        assert "lease_seconds" in str(exc)
    else:
        raise AssertionError("short lease should be rejected")

    try:
        LeasedBrowserWorker(
            queue, worker_id="worker-a", lease_seconds=3,
            heartbeat_interval_seconds=3,
        )
    except ValueError as exc:
        assert "heartbeat interval" in str(exc)
    else:
        raise AssertionError("heartbeat interval must be shorter than lease")



def test_distributed_worker_run_forever_polls_until_graceful_stop() -> None:
    queue = FakeQueue()
    claims = 0
    original_claim = queue.claim

    def claim_once(
        worker_id: str, *, lease_seconds: int = 60, job_kind: str | None = None
    ):
        nonlocal claims
        claims += 1
        if claims == 1:
            return original_claim(
                worker_id, lease_seconds=lease_seconds, job_kind=job_kind
            )
        return None

    queue.claim = claim_once  # type: ignore[method-assign]
    worker = LeasedBrowserWorker(queue, worker_id="worker-a", lease_seconds=3)
    stop = asyncio.Event()
    observed: list[str] = []

    async def execute(job: BrowserJob) -> None:
        observed.append(job.run_id)
        stop.set()

    processed = asyncio.run(
        worker.run_forever(execute, stop_event=stop, idle_sleep_seconds=0.01)
    )
    assert processed == 1
    assert observed == ["run-1"]
    assert claims == 1


def test_distributed_worker_run_forever_validates_idle_interval() -> None:
    queue = FakeQueue()
    worker = LeasedBrowserWorker(queue, worker_id="worker-a", lease_seconds=3)

    async def execute(_job: BrowserJob) -> None:
        return None

    try:
        asyncio.run(
            worker.run_forever(
                execute, stop_event=asyncio.Event(), idle_sleep_seconds=0
            )
        )
    except ValueError as exc:
        assert "idle_sleep_seconds" in str(exc)
    else:
        raise AssertionError("invalid idle interval was accepted")



def test_distributed_worker_requests_only_its_configured_job_kind() -> None:
    queue = FakeQueue()
    worker = LeasedBrowserWorker(
        queue, worker_id="worker-a", lease_seconds=3, job_kind="resume"
    )

    async def execute(job: BrowserJob) -> None:
        assert job.run_id == "run-1"

    result = asyncio.run(worker.run_once(execute))
    assert result.status == "succeeded"
    assert queue.claimed_kind == "resume"


def test_distributed_worker_rejects_unknown_job_kind() -> None:
    queue = FakeQueue()
    try:
        LeasedBrowserWorker(
            queue, worker_id="worker-a", lease_seconds=3,
            job_kind="maintenance",  # type: ignore[arg-type]
        )
    except ValueError as exc:
        assert "job_kind" in str(exc)
    else:
        raise AssertionError("unknown job kind should be rejected")



def test_distributed_worker_enforces_execution_deadline_and_fences_completion() -> None:
    queue = FakeQueue()
    worker = LeasedBrowserWorker(
        queue,
        worker_id="worker-a",
        lease_seconds=3,
        heartbeat_interval_seconds=0.01,
        execution_timeout_seconds=0.03,
    )
    cancelled = asyncio.Event()

    async def execute(_job: BrowserJob) -> None:
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    result = asyncio.run(worker.run_once(execute))
    assert result.status == "timed_out"
    assert result.error_code == "ExecutionTimeout"
    assert cancelled.is_set()
    assert queue.failed == {"error": "ExecutionTimeout", "retryable": False}
    assert not queue.acknowledged


def test_distributed_worker_validates_execution_deadline() -> None:
    queue = FakeQueue()
    for invalid in (0, -1, 86_401, True, float("inf"), "10"):
        try:
            LeasedBrowserWorker(
                queue,
                worker_id="worker-a",
                lease_seconds=3,
                execution_timeout_seconds=invalid,  # type: ignore[arg-type]
            )
        except ValueError as exc:
            assert "execution_timeout_seconds" in str(exc)
        else:
            raise AssertionError("invalid execution deadline was accepted")



def test_distributed_worker_completes_before_configured_execution_deadline() -> None:
    queue = FakeQueue()
    worker = LeasedBrowserWorker(
        queue, worker_id="worker-a", lease_seconds=3,
        heartbeat_interval_seconds=0.01, execution_timeout_seconds=1,
    )

    async def execute(_job: BrowserJob) -> None:
        await asyncio.sleep(0.01)

    result = asyncio.run(worker.run_once(execute))

    assert result.status == "succeeded"
    assert queue.acknowledged
    assert queue.failed is None


def test_distributed_worker_lease_loss_takes_precedence_over_execution_timeout() -> None:
    queue = FakeQueue(heartbeat_ok=False)
    worker = LeasedBrowserWorker(
        queue, worker_id="worker-a", lease_seconds=3,
        heartbeat_interval_seconds=0.01, execution_timeout_seconds=0.2,
    )
    cancelled = asyncio.Event()

    async def execute(_job: BrowserJob) -> None:
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    result = asyncio.run(worker.run_once(execute))

    assert result.status == "lease_lost"
    assert result.error_code == "lease_fenced"
    assert cancelled.is_set()
    assert queue.failed == {"error": "worker_lease_fenced", "retryable": False}
    assert not queue.acknowledged


def test_distributed_worker_rejects_nan_execution_deadline() -> None:
    queue = FakeQueue()
    try:
        LeasedBrowserWorker(
            queue, worker_id="worker-a", lease_seconds=3,
            execution_timeout_seconds=float("nan"),
        )
    except ValueError as exc:
        assert "execution_timeout_seconds" in str(exc)
    else:
        raise AssertionError("NaN execution deadline should be rejected")



def test_distributed_worker_fails_stop_if_executor_ignores_lease_loss_cancellation() -> None:
    import pytest
    from agentproof.distributed_worker import ExecutorCancellationTimeout

    queue = FakeQueue(heartbeat_ok=False)
    worker = LeasedBrowserWorker(
        queue, worker_id="worker-a", lease_seconds=3,
        heartbeat_interval_seconds=0.01,
    )
    release = asyncio.Event()

    async def execute(_job: BrowserJob) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Simulate a broken executor that suppresses cancellation.
            await release.wait()

    with pytest.raises(ExecutorCancellationTimeout, match="terminate worker process"):
        asyncio.run(worker.run_once(execute))
    assert queue.failed == {"error": "worker_lease_fenced", "retryable": False}
    assert not queue.acknowledged



def test_distributed_worker_dead_letters_when_final_ack_is_fenced() -> None:
    queue = FakeQueue(acknowledge_ok=False)
    worker = LeasedBrowserWorker(queue, worker_id="worker-a", lease_seconds=3)

    async def execute(_job: BrowserJob) -> None:
        return None

    result = asyncio.run(worker.run_once(execute))
    assert result.status == "lease_lost"
    assert result.error_code == "lease_fenced"
    assert queue.failed == {"error": "worker_lease_fenced", "retryable": False}



def test_distributed_worker_fails_stop_if_external_cancellation_leaves_executor_alive() -> None:
    import pytest
    from agentproof.distributed_worker import ExecutorCancellationTimeout

    queue = FakeQueue()
    worker = LeasedBrowserWorker(queue, worker_id="worker-a", lease_seconds=3)
    release = asyncio.Event()

    async def execute(_job: BrowserJob) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Simulate an executor that suppresses cancellation during shutdown.
            await release.wait()

    async def scenario() -> None:
        task = asyncio.create_task(worker.run_once(execute))
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(
            ExecutorCancellationTimeout,
            match="ignored worker shutdown cancellation",
        ):
            await task

    asyncio.run(scenario())
