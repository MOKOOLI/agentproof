"""Supervised worker process entry point with graceful SIGINT/SIGTERM shutdown.

The configured factory is trusted deployment code. Never derive its module
path or callable from an API request, Marketplace package, or browser task.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import os
import signal
from collections.abc import Callable
from typing import Any, Protocol, cast


logger = logging.getLogger("agentproof.worker")


class WorkerServiceProtocol(Protocol):
    async def run_forever(self, *, stop_event: asyncio.Event) -> int: ...


def run_worker_process(service: WorkerServiceProtocol) -> int:
    """Run a worker service until SIGINT/SIGTERM and restore signal handlers."""
    if not callable(getattr(service, "run_forever", None)):
        raise ValueError("service must provide async run_forever(stop_event=...)")

    async def run() -> int:
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        installed_loop_handlers: list[signal.Signals] = []
        previous_signal_handlers: dict[signal.Signals, Any] = {}

        def request_stop(_signum: int, _frame: Any) -> None:
            loop.call_soon_threadsafe(stop_event.set)

        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(signum, stop_event.set)
                installed_loop_handlers.append(signum)
            except (NotImplementedError, RuntimeError, ValueError):
                try:
                    previous_signal_handlers[signum] = signal.getsignal(signum)
                    signal.signal(signum, request_stop)
                except (ValueError, OSError) as exc:
                    raise RuntimeError(
                        "AgentProof worker must run in the main process thread "
                        "to install graceful shutdown handlers"
                    ) from exc

        try:
            processed = await service.run_forever(stop_event=stop_event)
        finally:
            for signum in installed_loop_handlers:
                loop.remove_signal_handler(signum)
            for signum, previous in previous_signal_handlers.items():
                signal.signal(signum, previous)

        if isinstance(processed, bool) or not isinstance(processed, int) or processed < 0:
            raise RuntimeError("worker service returned an invalid processed-job count")
        return processed

    return asyncio.run(run())


def _load_worker_service(factory_spec: str) -> WorkerServiceProtocol:
    """Load a deployment-owned factory and extract its worker service."""
    module_name, separator, attribute = factory_spec.partition(":")
    if not separator or not module_name.strip() or not attribute.strip():
        raise ValueError(
            "AGENTPROOF_WORKER_FACTORY must use the trusted module:callable format"
        )
    module = importlib.import_module(module_name)
    factory: Callable[[], Any] = getattr(module, attribute)
    if not callable(factory):
        raise ValueError("configured worker factory is not callable")
    components = factory()
    service = getattr(components, "worker_service", components)
    if not callable(getattr(service, "run_forever", None)):
        raise ValueError(
            "worker factory must return WorkerComponents or a service with run_forever"
        )
    return cast(WorkerServiceProtocol, service)


def main() -> None:
    """Console entry point; all secrets and runtime factories come from deployment."""
    logging.basicConfig(
        level=os.environ.get("AGENTPROOF_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    factory_spec = os.environ.get("AGENTPROOF_WORKER_FACTORY", "")
    if not factory_spec:
        raise SystemExit(
            "Set AGENTPROOF_WORKER_FACTORY to a trusted deployment module:callable"
        )
    try:
        service = _load_worker_service(factory_spec)
        processed = run_worker_process(service)
    except Exception:
        logger.exception("AgentProof worker stopped with an error")
        raise
    logger.info("AgentProof worker stopped gracefully; processed_jobs=%d", processed)
