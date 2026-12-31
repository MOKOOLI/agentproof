from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import agentproof.worker_process as worker_process
from agentproof.distributed_worker import ExecutorCancellationTimeout


class FakeWorkerService:
    async def run_forever(self, *, stop_event: asyncio.Event) -> int:
        assert isinstance(stop_event, asyncio.Event)
        stop_event.set()
        return 7


def test_run_worker_process_waits_for_service_and_returns_processed_count() -> None:
    assert worker_process.run_worker_process(FakeWorkerService()) == 7


def test_run_worker_process_rejects_invalid_service() -> None:
    with pytest.raises(ValueError, match="run_forever"):
        worker_process.run_worker_process(object())  # type: ignore[arg-type]


def test_worker_factory_loader_extracts_worker_service(monkeypatch: pytest.MonkeyPatch) -> None:
    service = FakeWorkerService()
    module = SimpleNamespace(build=lambda: SimpleNamespace(worker_service=service))
    monkeypatch.setattr(worker_process.importlib, "import_module", lambda _name: module)

    assert worker_process._load_worker_service("deployment.worker:build") is service


@pytest.mark.parametrize("factory_spec", ["", "worker", ":build", "worker:"])
def test_worker_factory_loader_rejects_invalid_spec(factory_spec: str) -> None:
    with pytest.raises(ValueError, match="module:callable"):
        worker_process._load_worker_service(factory_spec)


def test_worker_factory_loader_rejects_non_callable_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        worker_process.importlib,
        "import_module",
        lambda _name: SimpleNamespace(build=object()),
    )
    with pytest.raises(ValueError, match="not callable"):
        worker_process._load_worker_service("deployment.worker:build")


def test_worker_main_requires_trusted_factory_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTPROOF_WORKER_FACTORY", raising=False)
    with pytest.raises(SystemExit, match="AGENTPROOF_WORKER_FACTORY"):
        worker_process.main()


def test_worker_main_loads_deployment_factory_and_runs_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = SimpleNamespace(build=lambda: FakeWorkerService())
    monkeypatch.setattr(worker_process.importlib, "import_module", lambda _name: module)
    monkeypatch.setenv("AGENTPROOF_WORKER_FACTORY", "deployment.worker:build")
    monkeypatch.setenv("AGENTPROOF_LOG_LEVEL", "CRITICAL")

    worker_process.main()


def test_fatal_executor_cancellation_timeout_escapes_process_runner() -> None:
    class StuckExecutorService:
        async def run_forever(self, *, stop_event: asyncio.Event) -> int:
            raise ExecutorCancellationTimeout(
                "executor ignored cancellation; supervisor must terminate worker"
            )

    with pytest.raises(ExecutorCancellationTimeout, match="supervisor must terminate"):
        worker_process.run_worker_process(StuckExecutorService())
