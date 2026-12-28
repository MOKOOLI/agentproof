from __future__ import annotations

import asyncio

import pytest

from agentproof.browser_executor_router import BrowserExecutorRouter
from agentproof.browser_queue import BrowserJob
from agentproof.distributed_worker import LeasedBrowserWorker
from agentproof.browser_worker_service import BrowserWorkerService


class _Queue:
    def __init__(self):
        self.reaped = 0

    def reap_expired(self, *, batch_size=100):
        self.reaped += 1
        self.reap_batch_size = batch_size
        return 1

    def claim(self, worker_id, *, lease_seconds=60, job_kind=None):
        self.claimed_kind = job_kind
        return None

    def heartbeat(self, job_id, worker_id, lease_token, *, lease_seconds=60):
        return True

    def acknowledge(self, job_id, worker_id, lease_token):
        return True

    def fail(self, job_id, worker_id, lease_token, **kwargs):
        return True


class _Dispatcher:
    def __init__(self):
        self.calls = []

    def dispatch_pending(self, tenant_id, *, limit=50, max_attempts=3):
        self.calls.append((tenant_id, limit, max_attempts))
        return 2


async def _noop(_job: BrowserJob) -> None:
    return None


class _ResumeNoop:
    worker_id = "worker-a"

    async def __call__(self, _job: BrowserJob) -> None:
        return None


def _service(*, tenant_ids=lambda: ("tenant-a", "tenant-b")):
    worker = LeasedBrowserWorker(_Queue(), worker_id="worker-a")
    dispatcher = _Dispatcher()
    router = BrowserExecutorRouter(_noop, _ResumeNoop(), worker_id="worker-a")
    service = BrowserWorkerService(
        worker, router, dispatcher, tenant_ids=tenant_ids,
        dispatch_limit=12, max_attempts=4,
    )
    return service, dispatcher


def test_service_dispatches_each_trusted_tenant_before_claiming():
    service, dispatcher = _service()

    outcome = asyncio.run(service.run_once())

    assert outcome.status == "empty"
    assert service.worker.queue.reaped == 1
    assert dispatcher.calls == [
        ("tenant-a", 12, 4),
        ("tenant-b", 12, 4),
    ]


def test_service_rejects_string_as_tenant_collection():
    service, _ = _service(tenant_ids=lambda: "tenant-a")

    with pytest.raises(ValueError, match="iterable of tenant IDs"):
        asyncio.run(service.dispatch_once())


def test_service_rejects_duplicate_tenant_ids():
    service, _ = _service(tenant_ids=lambda: ("tenant-a", "tenant-a"))

    with pytest.raises(ValueError, match="duplicate"):
        asyncio.run(service.dispatch_once())


def test_service_rejects_invalid_dispatch_count():
    class BadDispatcher:
        def dispatch_pending(self, tenant_id, *, limit=50, max_attempts=3):
            return -1

    worker = LeasedBrowserWorker(_Queue(), worker_id="worker-a")
    router = BrowserExecutorRouter(_noop, _ResumeNoop(), worker_id="worker-a")
    service = BrowserWorkerService(
        worker, router, BadDispatcher(), tenant_ids=lambda: ("tenant-a",)
    )

    with pytest.raises(RuntimeError, match="invalid dispatch count"):
        asyncio.run(service.dispatch_once())


def test_service_requires_worker_and_executor():
    worker = LeasedBrowserWorker(_Queue(), worker_id="worker-a")
    dispatcher = _Dispatcher()

    with pytest.raises(ValueError, match="worker"):
        BrowserWorkerService(object(), _noop, dispatcher, tenant_ids=lambda: ())

    with pytest.raises(ValueError, match="executor"):
        BrowserWorkerService(worker, None, dispatcher, tenant_ids=lambda: ())



def test_service_passes_configured_bounded_reaper_batch_size():
    worker = LeasedBrowserWorker(_Queue(), worker_id="worker-a")
    dispatcher = _Dispatcher()
    router = BrowserExecutorRouter(_noop, _ResumeNoop(), worker_id="worker-a")
    service = BrowserWorkerService(
        worker, router, dispatcher, tenant_ids=lambda: (),
        reap_batch_size=275,
    )

    recovered = asyncio.run(service.reap_expired_once())

    assert recovered == 1
    assert worker.queue.reap_batch_size == 275


def test_service_keeps_legacy_reaper_adapter_compatibility():
    class LegacyQueue(_Queue):
        def reap_expired(self):
            self.reaped += 1
            return 2

    queue = LegacyQueue()
    worker = LeasedBrowserWorker(queue, worker_id="worker-a")
    dispatcher = _Dispatcher()
    router = BrowserExecutorRouter(_noop, _ResumeNoop(), worker_id="worker-a")
    service = BrowserWorkerService(
        worker, router, dispatcher, tenant_ids=lambda: (),
    )

    assert asyncio.run(service.reap_expired_once()) == 2


def test_service_validates_reaper_batch_size():
    worker = LeasedBrowserWorker(_Queue(), worker_id="worker-a")
    dispatcher = _Dispatcher()
    router = BrowserExecutorRouter(_noop, _ResumeNoop(), worker_id="worker-a")
    for invalid in (0, -1, 10_001, True, 1.5):
        with pytest.raises(ValueError, match="reap_batch_size"):
            BrowserWorkerService(
                worker, router, dispatcher, tenant_ids=lambda: (),
                reap_batch_size=invalid,
            )
