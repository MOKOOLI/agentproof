"""Lease-aware asynchronous orchestration for PostgreSQL browser jobs.

The worker delegates one already-leased job to an injected handler. It renews
leases while work is active and stops work when ownership is lost. It does not
decide browser policy or deserialize executable plans from queue payloads.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from agentproof.browser_queue import BrowserJob


class BrowserJobQueueProtocol(Protocol):
    def claim(self, worker_id: str, *, lease_seconds: int = 60) -> BrowserJob | None: ...
    def heartbeat(
        self, job_id: str, worker_id: str, lease_token: str, *, lease_seconds: int = 60
    ) -> bool: ...
    def acknowledge(self, job_id: str, worker_id: str, lease_token: str) -> bool: ...
    def fail(
        self, job_id: str, worker_id: str, lease_token: str, *, error: str,
        retryable: bool = True, retry_delay_seconds: int = 5,
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class BrowserJobWorkerResult:
    status: str
    job_id: str | None = None


class LeasedBrowserJobWorker:
    """Run one job at a time with heartbeat renewal and lease fencing.

    The handler must create an isolated browser context for each run and must
    re-check run state, installation consent, policy, cancellation and budgets.
    Queue retries are opt-in through is_retryable: uncertain external effects
    must not be replayed automatically.
    """

    def __init__(
        self,
        queue: BrowserJobQueueProtocol,
        handler: Callable[[BrowserJob], Awaitable[None]],
        *,
        worker_id: str,
        lease_seconds: int = 60,
        heartbeat_interval_seconds: float = 15,
        retry_delay_seconds: int = 5,
        is_retryable: Callable[[Exception], bool] | None = None,
    ) -> None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string")
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or not 3 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be an integer between 3 and 3600")
        if (
            isinstance(heartbeat_interval_seconds, bool)
            or not isinstance(heartbeat_interval_seconds, (int, float))
            or heartbeat_interval_seconds <= 0
            or heartbeat_interval_seconds >= lease_seconds
        ):
            raise ValueError("heartbeat interval must be positive and shorter than the lease")
        if isinstance(retry_delay_seconds, bool) or not isinstance(retry_delay_seconds, int) or not 1 <= retry_delay_seconds <= 86400:
            raise ValueError("retry_delay_seconds must be between 1 and 86400")
        self.queue = queue
        self.handler = handler
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.heartbeat_interval_seconds = float(heartbeat_interval_seconds)
        self.retry_delay_seconds = retry_delay_seconds
        self.is_retryable = is_retryable or (lambda _exc: False)

    async def run_once(self) -> BrowserJobWorkerResult:
        """Claim and process at most one job; return idle when none is available."""
        job = await asyncio.to_thread(
            self.queue.claim, self.worker_id, lease_seconds=self.lease_seconds
        )
        if job is None:
            return BrowserJobWorkerResult("idle")
        if not job.lease_token:
            raise RuntimeError("claimed browser job has no lease token")

        task = asyncio.create_task(self.handler(job))
        try:
            while True:
                done, _pending = await asyncio.wait(
                    {task}, timeout=self.heartbeat_interval_seconds
                )
                if task in done:
                    await task
                    acknowledged = await asyncio.to_thread(
                        self.queue.acknowledge,
                        job.job_id,
                        self.worker_id,
                        job.lease_token,
                    )
                    return BrowserJobWorkerResult(
                        "succeeded" if acknowledged else "lease_lost", job.job_id
                    )

                renewed = await asyncio.to_thread(
                    self.queue.heartbeat,
                    job.job_id,
                    self.worker_id,
                    job.lease_token,
                    lease_seconds=self.lease_seconds,
                )
                if not renewed:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    return BrowserJobWorkerResult("lease_lost", job.job_id)
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        except Exception as exc:
            retryable = bool(self.is_retryable(exc))
            recorded = await asyncio.to_thread(
                self.queue.fail,
                job.job_id,
                self.worker_id,
                job.lease_token,
                error=type(exc).__name__,
                retryable=retryable,
                retry_delay_seconds=self.retry_delay_seconds,
            )
            return BrowserJobWorkerResult(
                "retry_scheduled" if recorded and retryable
                else "failed" if recorded else "lease_lost",
                job.job_id,
            )
