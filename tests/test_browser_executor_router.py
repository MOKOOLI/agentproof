from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from agentproof.browser_executor_router import BrowserExecutorRouter
from agentproof.browser_queue import BrowserJob


def _job(*, kind: str = "run", attempt_id: str | None = None, owner: str = "worker-a") -> BrowserJob:
    return BrowserJob(
        job_id="job-1",
        tenant_id="tenant-a",
        run_id="run-1",
        status="leased",
        attempts=1,
        max_attempts=3,
        available_at=datetime.now(UTC),
        lease_owner=owner,
        lease_token="lease-token",
        lease_expires_at=datetime.now(UTC),
        last_error=None,
        job_kind=kind,
        attempt_id=attempt_id,
    )


class ResumeExecutor:
    worker_id = "worker-a"

    def __init__(self) -> None:
        self.jobs: list[BrowserJob] = []

    async def __call__(self, job: BrowserJob) -> None:
        self.jobs.append(job)


def test_router_dispatches_normal_and_resume_jobs_to_distinct_executors() -> None:
    normal_jobs: list[BrowserJob] = []
    resume = ResumeExecutor()

    async def run_executor(job: BrowserJob) -> None:
        normal_jobs.append(job)

    router = BrowserExecutorRouter(run_executor, resume, worker_id="worker-a")
    normal = _job()
    resumed = _job(kind="resume", attempt_id="attempt-1")

    asyncio.run(router(normal))
    asyncio.run(router(resumed))

    assert normal_jobs == [normal]
    assert resume.jobs == [resumed]


@pytest.mark.parametrize(
    ("job", "message"),
    [
        (_job(kind="resume"), "attempt identifier"),
        (_job(kind="run", attempt_id="attempt-1"), "must not carry"),
        (_job(kind="unknown"), "unsupported"),
        (_job(owner="other-worker"), "not leased"),
    ],
)
def test_router_rejects_malformed_or_wrongly_owned_jobs(
    job: BrowserJob, message: str,
) -> None:
    async def noop(_job: BrowserJob) -> None:
        return None

    resume = ResumeExecutor()
    router = BrowserExecutorRouter(noop, resume, worker_id="worker-a")
    with pytest.raises((ValueError, PermissionError), match=message):
        asyncio.run(router(job))


def test_router_requires_resume_executor_worker_identity_to_match() -> None:
    async def noop(_job: BrowserJob) -> None:
        return None

    resume = ResumeExecutor()
    resume.worker_id = "worker-b"
    with pytest.raises(ValueError, match="must match"):
        BrowserExecutorRouter(noop, resume, worker_id="worker-a")
