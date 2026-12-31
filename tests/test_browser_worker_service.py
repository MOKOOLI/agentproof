from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from agentproof.browser_executor_router import BrowserExecutorRouter
from agentproof.browser_queue import BrowserJob
from agentproof.distributed_worker import LeasedBrowserWorker
from agentproof.browser_worker_service import BrowserWorkerService, WorkerAdmissionGate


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



def test_service_run_batch_reaps_and_dispatches_once_for_multiple_jobs():
    class MultiQueue(_Queue):
        def __init__(self):
            super().__init__()
            self.remaining = 3

        def claim(self, worker_id, *, lease_seconds=60, job_kind=None):
            self.claimed_kind = job_kind
            if self.remaining == 0:
                return None
            self.remaining -= 1
            return BrowserJob(
                job_id=f"job-{self.remaining}",
                tenant_id="tenant-a",
                run_id=f"run-{self.remaining}",
                status="leased",
                attempts=1,
                max_attempts=3,
                available_at=datetime.now(UTC),
                lease_owner=worker_id,
                lease_token=f"token-{self.remaining}",
                lease_expires_at=__import__("datetime").datetime.now().astimezone(),
                last_error=None,
            )

    queue = MultiQueue()
    worker = LeasedBrowserWorker(queue, worker_id="worker-a", lease_seconds=3)
    dispatcher = _Dispatcher()
    observed = []

    async def execute(job):
        observed.append(job.run_id)

    router = BrowserExecutorRouter(execute, _ResumeNoop(), worker_id="worker-a")
    service = BrowserWorkerService(
        worker, router, dispatcher, tenant_ids=lambda: ("tenant-a",),
        max_jobs_per_cycle=3,
    )
    outcomes = asyncio.run(service.run_batch())

    assert len(outcomes) == 3
    assert [item.status for item in outcomes] == ["succeeded"] * 3
    assert len(observed) == 3
    assert queue.reaped == 1
    assert dispatcher.calls == [("tenant-a", 50, 3)]


def test_service_run_batch_stops_between_jobs_when_shutdown_requested():
    class MultiQueue(_Queue):
        def __init__(self):
            super().__init__()
            self.claims = 0

        def claim(self, worker_id, *, lease_seconds=60, job_kind=None):
            self.claims += 1
            return BrowserJob(
                job_id=f"job-{self.claims}", tenant_id="tenant-a",
                run_id=f"run-{self.claims}", status="leased", attempts=1,
                max_attempts=3,
                available_at=__import__("datetime").datetime.now().astimezone(),
                lease_owner=worker_id, lease_token=f"token-{self.claims}",
                lease_expires_at=__import__("datetime").datetime.now().astimezone(),
                last_error=None,
            )

    queue = MultiQueue()
    worker = LeasedBrowserWorker(queue, worker_id="worker-a", lease_seconds=3)
    dispatcher = _Dispatcher()
    stop = asyncio.Event()
    observed = []

    async def execute(job):
        observed.append(job.run_id)
        stop.set()

    router = BrowserExecutorRouter(execute, _ResumeNoop(), worker_id="worker-a")
    service = BrowserWorkerService(
        worker, router, dispatcher, tenant_ids=lambda: (),
        max_jobs_per_cycle=5,
    )
    outcomes = asyncio.run(service.run_batch(stop_event=stop))

    assert len(outcomes) == 1
    assert observed == ["run-1"]
    assert queue.claims == 1


def test_service_validates_max_jobs_per_cycle():
    worker = LeasedBrowserWorker(_Queue(), worker_id="worker-a")
    dispatcher = _Dispatcher()
    router = BrowserExecutorRouter(_noop, _ResumeNoop(), worker_id="worker-a")
    for invalid in (0, -1, 501, True, 2.5):
        with pytest.raises(ValueError, match="max_jobs_per_cycle"):
            BrowserWorkerService(
                worker, router, dispatcher, tenant_ids=lambda: (),
                max_jobs_per_cycle=invalid,
            )



def test_admission_gate_stops_dispatch_and_new_claims_until_reenabled():
    service, dispatcher = _service()
    gate = service.admission_gate
    gate.disable()

    paused = asyncio.run(service.run_once())

    assert paused.status == "paused"
    assert paused.job is None
    assert service.worker.queue.reaped == 1
    assert dispatcher.calls == []

    gate.enable()
    resumed = asyncio.run(service.run_once())

    assert resumed.status == "empty"
    assert service.worker.queue.reaped == 2
    assert dispatcher.calls == [("tenant-a", 12, 4), ("tenant-b", 12, 4)]


def test_admission_gate_stops_a_batch_between_jobs():
    class MultiQueue(_Queue):
        def __init__(self):
            super().__init__()
            self.claims = 0

        def claim(self, worker_id, *, lease_seconds=60, job_kind=None):
            self.claims += 1
            return BrowserJob(
                job_id=f"job-{self.claims}", tenant_id="tenant-a",
                run_id=f"run-{self.claims}", status="leased", attempts=1,
                max_attempts=3, available_at=datetime.now(UTC),
                lease_owner=worker_id, lease_token=f"token-{self.claims}",
                lease_expires_at=datetime.now(UTC), last_error=None,
            )

    queue = MultiQueue()
    worker = LeasedBrowserWorker(queue, worker_id="worker-a", lease_seconds=3)
    dispatcher = _Dispatcher()
    gate = WorkerAdmissionGate()
    observed = []

    async def execute(job):
        observed.append(job.run_id)
        gate.disable()

    router = BrowserExecutorRouter(execute, _ResumeNoop(), worker_id="worker-a")
    service = BrowserWorkerService(
        worker, router, dispatcher, tenant_ids=lambda: (),
        max_jobs_per_cycle=5, admission_gate=gate,
    )
    outcomes = asyncio.run(service.run_batch())

    assert len(outcomes) == 1
    assert observed == ["run-1"]
    assert queue.claims == 1


def test_durable_worker_control_fails_closed_and_recovers_after_database_outage():
    from types import SimpleNamespace

    class ControlStore:
        enabled = True
        unavailable = False

        def read_state(self):
            if self.unavailable:
                raise ConnectionError("database unavailable")
            return SimpleNamespace(enabled=self.enabled, epoch=1)

    service, dispatcher = _service(tenant_ids=lambda: ())
    control = ControlStore()
    service.control_store = control
    control.unavailable = True
    paused = asyncio.run(service.run_once())
    assert paused.status == "paused"
    assert service.worker.queue.reaped == 0
    assert dispatcher.calls == []

    control.unavailable = False
    resumed = asyncio.run(service.run_once())
    assert resumed.status == "empty"
    assert service.worker.queue.reaped == 1



@pytest.mark.parametrize(
    ("enabled", "epoch"),
    [
        ("true", 1),
        (True, True),
        (True, 0),
        (True, -1),
        (None, 1),
    ],
)
def test_durable_worker_control_rejects_malformed_state_fail_closed(enabled, epoch):
    from types import SimpleNamespace

    class ControlStore:
        def read_state(self):
            return SimpleNamespace(enabled=enabled, epoch=epoch)

    service, dispatcher = _service(tenant_ids=lambda: ())
    service.control_store = ControlStore()

    outcome = asyncio.run(service.run_once())

    assert outcome.status == "paused"
    assert outcome.job is None
    assert service.worker.queue.reaped == 0
    assert dispatcher.calls == []


def test_durable_pause_during_dispatch_stops_before_next_tenant():
    from types import SimpleNamespace

    class ControlStore:
        enabled = True

        def read_state(self):
            return SimpleNamespace(enabled=self.enabled, epoch=1)

    control = ControlStore()

    class PausingDispatcher(_Dispatcher):
        def dispatch_pending(self, tenant_id, *, limit=50, max_attempts=3):
            result = super().dispatch_pending(
                tenant_id, limit=limit, max_attempts=max_attempts
            )
            control.enabled = False
            return result

    worker = LeasedBrowserWorker(_Queue(), worker_id="worker-a")
    dispatcher = PausingDispatcher()
    router = BrowserExecutorRouter(_noop, _ResumeNoop(), worker_id="worker-a")
    service = BrowserWorkerService(
        worker, router, dispatcher,
        tenant_ids=lambda: ("tenant-a", "tenant-b"),
        control_store=control,
    )

    outcome = asyncio.run(service.run_once())

    assert outcome.status == "paused"
    assert dispatcher.calls == [("tenant-a", 50, 3)]
    assert worker.queue.reaped == 1


def test_durable_pause_after_dispatch_prevents_the_next_job_claim():
    from types import SimpleNamespace

    class ControlStore:
        enabled = True

        def read_state(self):
            return SimpleNamespace(enabled=self.enabled, epoch=1)

    control = ControlStore()

    class PausingDispatcher(_Dispatcher):
        def dispatch_pending(self, tenant_id, *, limit=50, max_attempts=3):
            result = super().dispatch_pending(
                tenant_id, limit=limit, max_attempts=max_attempts
            )
            control.enabled = False
            return result

    class ClaimTrackingQueue(_Queue):
        def __init__(self):
            super().__init__()
            self.claims = 0

        def claim(self, worker_id, *, lease_seconds=60, job_kind=None):
            self.claims += 1
            return None

    queue = ClaimTrackingQueue()
    worker = LeasedBrowserWorker(queue, worker_id="worker-a")
    dispatcher = PausingDispatcher()
    router = BrowserExecutorRouter(_noop, _ResumeNoop(), worker_id="worker-a")
    service = BrowserWorkerService(
        worker, router, dispatcher,
        tenant_ids=lambda: ("tenant-a",),
        control_store=control,
    )

    outcome = asyncio.run(service.run_once())

    assert outcome.status == "paused"
    assert dispatcher.calls == [("tenant-a", 50, 3)]
    assert queue.claims == 0
