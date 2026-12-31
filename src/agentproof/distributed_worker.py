"""Lease-fenced async consumer for the PostgreSQL browser job queue.

This module coordinates queue ownership only. The injected executor must load
authoritative tenant/run state, check cancellation and installation consent,
re-authorize every browser action, and create an isolated browser context.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol, cast

from agentproof.browser_queue import BrowserJob


class BrowserQueueProtocol(Protocol):
    def claim(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        job_kind: Literal["run", "resume"] | None = None,
    ) -> BrowserJob | None: ...

    def heartbeat(
        self, job_id: str, worker_id: str, lease_token: str, *,
        lease_seconds: int = 60,
    ) -> bool: ...

    def acknowledge(self, job_id: str, worker_id: str, lease_token: str) -> bool: ...

    def fail(
        self, job_id: str, worker_id: str, lease_token: str, *,
        error: str, retryable: bool = True, retry_delay_seconds: int = 5,
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class WorkerOutcome:
    """Result of one queue-consumption attempt."""

    status: str
    job: BrowserJob | None
    error_code: str | None = None


Executor = Callable[[BrowserJob], Awaitable[None]]
RetryClassifier = Callable[[Exception], bool]


class ExecutorCancellationTimeout(RuntimeError):
    """Raised when a browser executor ignores cancellation; process must stop."""


class LeasedBrowserWorker:
    """Consume one job while maintaining a fenced PostgreSQL lease.

    The default exception policy is non-retryable. Callers may opt into retries
    only for failures known to happen before any externally visible side effect.
    """

    def __init__(
        self,
        queue: BrowserQueueProtocol,
        *,
        worker_id: str,
        lease_seconds: int = 90,
        heartbeat_interval_seconds: float | None = None,
        retry_classifier: RetryClassifier | None = None,
        retry_delay_seconds: int = 5,
        job_kind: Literal["run", "resume"] | None = None,
        execution_timeout_seconds: float | None = None,
    ) -> None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string")
        if job_kind not in (None, "run", "resume"):
            raise ValueError("job_kind must be 'run', 'resume', or None")
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or not 3 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be an integer between 3 and 3600")
        interval = heartbeat_interval_seconds
        if interval is None:
            interval = max(1.0, lease_seconds / 3)
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not 0 < interval < lease_seconds:
            raise ValueError("heartbeat interval must be positive and shorter than the lease")
        if isinstance(retry_delay_seconds, bool) or not isinstance(retry_delay_seconds, int) or not 1 <= retry_delay_seconds <= 86_400:
            raise ValueError("retry_delay_seconds must be between 1 and 86400")
        self.queue = queue
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.heartbeat_interval_seconds = float(interval)
        self.retry_classifier = retry_classifier or (lambda _exc: False)
        self.retry_delay_seconds = retry_delay_seconds
        if execution_timeout_seconds is not None and (
            isinstance(execution_timeout_seconds, bool)
            or not isinstance(execution_timeout_seconds, (int, float))
            or not 0 < execution_timeout_seconds <= 86_400
        ):
            raise ValueError("execution_timeout_seconds must be between 0 and 86400")
        self.job_kind = job_kind
        self.execution_timeout_seconds = (
            None if execution_timeout_seconds is None
            else float(execution_timeout_seconds)
        )

    async def _heartbeat_until_stopped(
        self, job: BrowserJob, stop: asyncio.Event,
    ) -> bool:
        """Return True when the lease is lost; False on orderly shutdown."""
        token = job.lease_token
        if token is None:
            return True
        while True:
            try:
                await asyncio.wait_for(
                    stop.wait(), timeout=self.heartbeat_interval_seconds
                )
                return False
            except TimeoutError:
                try:
                    valid = await asyncio.to_thread(
                        self.queue.heartbeat,
                        job.job_id,
                        self.worker_id,
                        token,
                        lease_seconds=self.lease_seconds,
                    )
                except Exception:
                    # An unavailable lease authority cannot prove ownership.
                    # Fail closed and cancel the browser executor.
                    return True
                if not valid:
                    return True

    async def _mark_fenced_job_terminal(
        self, job: BrowserJob, token: str
    ) -> None:
        """Best-effort terminalize a fenced lease; never retry unknown effects."""
        try:
            await asyncio.to_thread(
                self.queue.fail,
                job.job_id,
                self.worker_id,
                token,
                error="worker_lease_fenced",
                retryable=False,
                retry_delay_seconds=self.retry_delay_seconds,
            )
        except Exception:
            # If PostgreSQL is unavailable, production reaping must dead-letter
            # expired leases rather than replaying potentially side-effectful work.
            return

    async def run_once(self, executor: Executor) -> WorkerOutcome:
        """Claim and execute at most one job; never trust queue data as a plan."""
        if not callable(executor):
            raise ValueError("executor must be callable")
        if self.job_kind is None:
            # Preserve compatibility with queue adapters that implement the
            # original unfiltered claim contract.
            job = await asyncio.to_thread(
                self.queue.claim, self.worker_id, lease_seconds=self.lease_seconds
            )
        else:
            job = await asyncio.to_thread(
                self.queue.claim,
                self.worker_id,
                lease_seconds=self.lease_seconds,
                job_kind=self.job_kind,
            )
        if job is None:
            return WorkerOutcome("empty", None)
        token = job.lease_token
        if job.status != "leased" or not token:
            return WorkerOutcome("invalid_lease", job, "missing_lease_identity")

        stop = asyncio.Event()
        heartbeat_task: asyncio.Task[bool] = asyncio.create_task(
            self._heartbeat_until_stopped(job, stop)
        )
        execution_task: asyncio.Future[None] = asyncio.ensure_future(executor(job))
        try:
            wait_set: set[asyncio.Future[object]] = {
                cast(asyncio.Future[object], execution_task),
                cast(asyncio.Future[object], heartbeat_task),
            }
            done, _ = await asyncio.wait(
                wait_set,
                timeout=self.execution_timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                # A deadline is a terminal execution failure by default: browser
                # side effects may already have occurred, so never retry blindly.
                execution_task.cancel()
                # Never let this worker claim another job while a previous
                # browser coroutine is still alive after cancellation.
                stopped, _ = await asyncio.wait({execution_task}, timeout=1.0)
                stop.set()
                lease_lost = await heartbeat_task
                if lease_lost:
                    await self._mark_fenced_job_terminal(job, token)
                    if not stopped:
                        raise ExecutorCancellationTimeout(
                            "browser executor ignored lease-loss cancellation; terminate worker process"
                        )
                    return WorkerOutcome("lease_lost", job, "lease_fenced")
                accepted = await asyncio.to_thread(
                    self.queue.fail,
                    job.job_id,
                    self.worker_id,
                    token,
                    error="ExecutionTimeout",
                    retryable=False,
                    retry_delay_seconds=self.retry_delay_seconds,
                )
                if not accepted:
                    if not stopped:
                        raise ExecutorCancellationTimeout(
                            "browser executor ignored timeout cancellation; terminate worker process"
                        )
                    return WorkerOutcome("lease_lost", job, "lease_fenced")
                if not stopped:
                    raise ExecutorCancellationTimeout(
                        "browser executor ignored timeout cancellation; terminate worker process"
                    )
                return WorkerOutcome("timed_out", job, "ExecutionTimeout")
            if heartbeat_task in done and heartbeat_task.result():
                execution_task.cancel()
                stopped, _ = await asyncio.wait({execution_task}, timeout=1.0)
                await self._mark_fenced_job_terminal(job, token)
                if not stopped:
                    raise ExecutorCancellationTimeout(
                        "browser executor ignored lease-loss cancellation; terminate worker process"
                    )
                return WorkerOutcome("lease_lost", job, "lease_fenced")

            try:
                await execution_task
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                stop.set()
                lease_lost = await heartbeat_task
                if lease_lost:
                    await self._mark_fenced_job_terminal(job, token)
                    return WorkerOutcome("lease_lost", job, "lease_fenced")
                retryable = bool(self.retry_classifier(exc))
                accepted = await asyncio.to_thread(
                    self.queue.fail,
                    job.job_id,
                    self.worker_id,
                    token,
                    error=type(exc).__name__[:500],
                    retryable=retryable,
                    retry_delay_seconds=self.retry_delay_seconds,
                )
                if not accepted:
                    return WorkerOutcome("lease_lost", job, "lease_fenced")
                return WorkerOutcome(
                    "retry_scheduled" if retryable else "dead_lettered",
                    job,
                    type(exc).__name__,
                )

            stop.set()
            lease_lost = await heartbeat_task
            if lease_lost:
                await self._mark_fenced_job_terminal(job, token)
                return WorkerOutcome("lease_lost", job, "lease_fenced")
            acknowledged = await asyncio.to_thread(
                self.queue.acknowledge, job.job_id, self.worker_id, token
            )
            if not acknowledged:
                await self._mark_fenced_job_terminal(job, token)
                return WorkerOutcome("lease_lost", job, "lease_fenced")
            return WorkerOutcome("succeeded", job)
        finally:
            stop.set()
            forget_epoch = getattr(self.queue, "forget_claim_epoch", None)
            if callable(forget_epoch):
                try:
                    await asyncio.to_thread(forget_epoch, job.job_id)
                except Exception:
                    pass
            if not heartbeat_task.done():
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except asyncio.CancelledError:
                    pass
            if not execution_task.done():
                execution_task.cancel()
                stopped, _ = await asyncio.wait({execution_task}, timeout=1.0)
                if not stopped:
                    # External task cancellation and unexpected exits must obey
                    # the same fail-stop rule as lease loss and execution timeout.
                    # A coroutine that survives cancellation may still control a
                    # live browser context or perform side effects.
                    raise ExecutorCancellationTimeout(
                        "browser executor ignored worker shutdown cancellation; terminate worker process"
                    )


    async def run_forever(
        self,
        executor: Executor,
        *,
        stop_event: asyncio.Event,
        idle_sleep_seconds: float = 1.0,
    ) -> int:
        """Poll continuously until stopped; finish an active job before exit.

        Returns the number of non-empty jobs whose processing attempt ended.
        Shutdown is graceful: stop_event is observed between jobs, not used to
        interrupt an in-flight browser operation.
        """
        if not isinstance(stop_event, asyncio.Event):
            raise ValueError("stop_event must be an asyncio.Event")
        if (
            isinstance(idle_sleep_seconds, bool)
            or not isinstance(idle_sleep_seconds, (int, float))
            or idle_sleep_seconds <= 0
            or idle_sleep_seconds > 60
        ):
            raise ValueError("idle_sleep_seconds must be between 0 and 60")
        processed = 0
        while not stop_event.is_set():
            outcome = await self.run_once(executor)
            if outcome.job is not None:
                processed += 1
                continue
            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=float(idle_sleep_seconds)
                )
            except TimeoutError:
                continue
        return processed
