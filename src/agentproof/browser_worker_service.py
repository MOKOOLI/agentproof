"""Application-level composition for dispatching and consuming browser jobs.

This service joins the transactional outbox dispatcher to the lease-fenced
worker. It deliberately accepts trusted server-side tenant enumeration and
already-constructed trusted executors; it does not create identity, policy,
database, or sandbox configuration from request data.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import threading
from collections.abc import Callable, Iterable, Mapping
from typing import Protocol

from agentproof.distributed_worker import (
    Executor,
    LeasedBrowserWorker,
    WorkerOutcome,
)


class OutboxDispatcher(Protocol):
    """Tenant-scoped dispatcher contract."""

    def dispatch_pending(
        self, tenant_id: str, *, limit: int = 50, max_attempts: int = 3
    ) -> int: ...


TenantProvider = Callable[[], Iterable[str]]
logger = logging.getLogger(__name__)


class WorkerControlReader(Protocol):
    def read_state(self) -> object: ...


class WorkerAdmissionGate:
    """Thread-safe process-local switch stopping new browser-job admission.

    Disabling prevents dispatch and new lease claims. It does not terminate
    an already executing job; each worker process must be controlled itself.
    """

    def __init__(self, *, enabled: bool = True) -> None:
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        self._enabled = enabled
        self._lock = threading.Lock()

    def enable(self) -> None:
        with self._lock:
            self._enabled = True

    def disable(self) -> None:
        with self._lock:
            self._enabled = False

    @property
    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled


class BrowserWorkerService:
    """Dispatch trusted outbox rows and consume jobs with one configured worker.

    `tenant_ids` must enumerate tenants from trusted server configuration or
    an authenticated control-plane source. It must never be populated from
    browser jobs, user input, or public API request bodies.
    """

    def __init__(
        self,
        worker: LeasedBrowserWorker,
        executor: Executor,
        dispatcher: OutboxDispatcher,
        *,
        tenant_ids: TenantProvider,
        dispatch_limit: int = 50,
        max_attempts: int = 3,
        idle_sleep_seconds: float = 1.0,
        reap_batch_size: int = 100,
        max_jobs_per_cycle: int = 10,
        admission_gate: WorkerAdmissionGate | None = None,
        control_store: WorkerControlReader | None = None,
    ) -> None:
        if not isinstance(worker, LeasedBrowserWorker):
            raise ValueError("worker must be a LeasedBrowserWorker")
        if not callable(executor):
            raise ValueError("executor must be callable")
        if not callable(getattr(dispatcher, "dispatch_pending", None)):
            raise ValueError("dispatcher must provide dispatch_pending")
        if not callable(tenant_ids):
            raise ValueError("tenant_ids must be a trusted callable")
        for name, value, maximum in (
            ("dispatch_limit", dispatch_limit, 500),
            ("max_attempts", max_attempts, 100),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
                raise ValueError(
                f"{name} must be between 1 and {maximum}"
            )
        if isinstance(reap_batch_size, bool) or not isinstance(reap_batch_size, int) or not 1 <= reap_batch_size <= 10_000:
            raise ValueError("reap_batch_size must be an integer between 1 and 10000")
        if isinstance(max_jobs_per_cycle, bool) or not isinstance(max_jobs_per_cycle, int) or not 1 <= max_jobs_per_cycle <= 500:
            raise ValueError("max_jobs_per_cycle must be an integer between 1 and 500")
        if (
            isinstance(idle_sleep_seconds, bool)
            or not isinstance(idle_sleep_seconds, (int, float))
            or not 0 < idle_sleep_seconds <= 60
        ):
            raise ValueError("idle_sleep_seconds must be greater than 0 and at most 60")
        self.worker = worker
        self.executor = executor
        self.dispatcher = dispatcher
        self.tenant_ids = tenant_ids
        self.dispatch_limit = dispatch_limit
        self.max_attempts = max_attempts
        self.idle_sleep_seconds = float(idle_sleep_seconds)
        self.reap_batch_size = reap_batch_size
        self.max_jobs_per_cycle = max_jobs_per_cycle
        if admission_gate is not None and not isinstance(admission_gate, WorkerAdmissionGate):
            raise ValueError("admission_gate must be a WorkerAdmissionGate")
        self.admission_gate = admission_gate or WorkerAdmissionGate()
        if control_store is not None and not callable(getattr(control_store, "read_state", None)):
            raise ValueError("control_store must provide read_state")
        self.control_store = control_store

    async def _durable_admission_enabled(self) -> bool:
        """Refresh shared control state; any read/validation error fails closed."""
        if self.control_store is None:
            return True
        try:
            state = await asyncio.to_thread(self.control_store.read_state)
            enabled = getattr(state, "enabled", None)
            epoch = getattr(state, "epoch", None)
            if not isinstance(enabled, bool) or isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
                raise RuntimeError("durable worker control state is invalid")
            return enabled
        except Exception:
            logger.exception("durable worker control unavailable; admission remains closed")
            return False

    def _trusted_tenants(self) -> tuple[str, ...]:
        values = self.tenant_ids()
        if isinstance(values, (str, bytes)):
            raise ValueError("tenant provider must return an iterable of tenant IDs")
        tenants = tuple(values)
        if any(not isinstance(item, str) or not item.strip() for item in tenants):
            raise ValueError("tenant provider returned an invalid tenant ID")
        if len(set(tenants)) != len(tenants):
            raise ValueError("tenant provider returned duplicate tenant IDs")
        return tenants

    async def reap_expired_once(self) -> int:
        """Recover expired queue leases when the configured queue supports it."""
        reaper = getattr(self.worker.queue, "reap_expired", None)
        if not callable(reaper):
            return 0
        # Keep older queue adapters working while allowing PostgreSQL reapers
        # to bound each recovery pass explicitly.
        parameters: Mapping[str, inspect.Parameter]
        try:
            parameters = inspect.signature(reaper).parameters
        except (TypeError, ValueError):
            parameters = {}
        supports_batch = "batch_size" in parameters or any(
            item.kind is inspect.Parameter.VAR_KEYWORD
            for item in parameters.values()
        )
        if supports_batch:
            recovered = await asyncio.to_thread(
                reaper, batch_size=self.reap_batch_size
            )
        else:
            recovered = await asyncio.to_thread(reaper)
        if isinstance(recovered, bool) or not isinstance(recovered, int) or recovered < 0:
            raise RuntimeError("queue reaper returned an invalid recovery count")
        return recovered

    async def dispatch_once(self) -> int:
        """Dispatch pending outbox rows unless admission is disabled."""
        if not self.admission_gate.is_enabled or not await self._durable_admission_enabled():
            return 0
        total = 0
        for tenant_id in self._trusted_tenants():
            if not self.admission_gate.is_enabled or not await self._durable_admission_enabled():
                break
            dispatched = await asyncio.to_thread(
                self.dispatcher.dispatch_pending,
                tenant_id,
                limit=self.dispatch_limit,
                max_attempts=self.max_attempts,
            )
            if (
                isinstance(dispatched, bool)
                or not isinstance(dispatched, int)
                or dispatched < 0
            ):
                raise RuntimeError("outbox dispatcher returned an invalid dispatch count")
            total += dispatched
        return total

    async def run_once(self) -> WorkerOutcome:
        """Reap expired leases, then dispatch/consume only while admission is enabled."""
        if not await self._durable_admission_enabled():
            return WorkerOutcome("paused", None)
        await self.reap_expired_once()
        if not self.admission_gate.is_enabled or not await self._durable_admission_enabled():
            return WorkerOutcome("paused", None)
        await self.dispatch_once()
        if not self.admission_gate.is_enabled or not await self._durable_admission_enabled():
            return WorkerOutcome("paused", None)
        return await self.worker.run_once(self.executor)

    async def run_batch(
        self,
        *,
        max_jobs: int | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> tuple[WorkerOutcome, ...]:
        """Reap and dispatch once, then consume a bounded number of jobs."""
        limit = self.max_jobs_per_cycle if max_jobs is None else max_jobs
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("max_jobs must be an integer between 1 and 500")
        if stop_event is not None and not isinstance(stop_event, asyncio.Event):
            raise ValueError("stop_event must be an asyncio.Event")
        if not await self._durable_admission_enabled():
            return ()
        await self.reap_expired_once()
        if not self.admission_gate.is_enabled or not await self._durable_admission_enabled():
            return ()
        await self.dispatch_once()
        outcomes: list[WorkerOutcome] = []
        for _ in range(limit):
            if stop_event is not None and stop_event.is_set():
                break
            if not self.admission_gate.is_enabled or not await self._durable_admission_enabled():
                break
            outcome = await self.worker.run_once(self.executor)
            if outcome.job is None:
                break
            outcomes.append(outcome)
        return tuple(outcomes)

    async def run_forever(self, *, stop_event: asyncio.Event) -> int:
        """Run bounded dispatch/consume batches until graceful shutdown."""
        if not isinstance(stop_event, asyncio.Event):
            raise ValueError("stop_event must be an asyncio.Event")
        processed = 0
        while not stop_event.is_set():
            outcomes = await self.run_batch(stop_event=stop_event)
            processed += len(outcomes)
            if outcomes:
                continue
            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=self.idle_sleep_seconds
                )
            except TimeoutError:
                continue
        return processed
