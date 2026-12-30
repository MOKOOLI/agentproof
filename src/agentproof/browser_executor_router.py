"""Fail-closed routing between normal and approval-resume browser executors.

Queue records are references only. This router prevents a resume job from
falling through to the normal executor, which always starts at plan step zero.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable

from agentproof.browser_queue import BrowserJob


BrowserExecutor = Callable[[BrowserJob], Awaitable[None]]


class BrowserExecutorRouter:
    """Dispatch only well-formed run and resume jobs to their trusted executors."""

    def __init__(
        self,
        run_executor: BrowserExecutor,
        resume_executor: BrowserExecutor,
        *,
        worker_id: str,
    ) -> None:
        if not callable(run_executor) or not callable(resume_executor):
            raise ValueError("both trusted browser executors must be callable")
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string")
        resume_worker_id = getattr(resume_executor, "worker_id", None)
        if resume_worker_id != worker_id:
            raise ValueError("resume executor worker_id must match the queue worker")
        self.run_executor = run_executor
        self.resume_executor = resume_executor
        self.worker_id = worker_id

    async def __call__(self, job: BrowserJob) -> None:
        """Route one leased queue record without trusting it as execution data."""
        if job.status != "leased" or job.lease_owner != self.worker_id:
            raise PermissionError("browser job is not leased to this router's worker")
        if not isinstance(job.lease_token, str) or not job.lease_token.strip():
            raise PermissionError("browser job is missing its lease token")

        if job.job_kind == "run":
            if job.attempt_id is not None:
                raise ValueError("normal run jobs must not carry a resume attempt")
            await self.run_executor(job)
            return
        if job.job_kind == "resume":
            if not isinstance(job.attempt_id, str) or not job.attempt_id.strip():
                raise ValueError("resume jobs require an attempt identifier")
            await self.resume_executor(job)
            return
        raise ValueError("unsupported browser queue job kind")
