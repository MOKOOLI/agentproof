from __future__ import annotations

import asyncio
import json
from pathlib import Path
from collections.abc import Sequence

import pytest

from agentproof.kubernetes_sandbox import (
    CommandResult,
    KubernetesSandboxLauncher,
    SandboxCancelled,
    SandboxLeaseLost,
)


IMAGE = "registry.example.test/agentproof/browser@sha256:" + "a" * 64
RUN_ID = "b" * 32
CAPABILITY = b"x" * 48


class FakeKubectl:
    def __init__(self, *, phase: str = "Succeeded", conflict_on_kind: str | None = None) -> None:
        self.phase = phase
        self.conflict_on_kind = conflict_on_kind
        self.calls: list[tuple[list[str], str | None]] = []
        self.created: list[dict[str, object]] = []
        self.deleted: list[str] = []

    def __call__(
        self,
        args: Sequence[str],
        *,
        input_text: str | None,
        timeout: float,
    ) -> CommandResult:
        command = list(args)
        self.calls.append((command, input_text))
        if "create" in command:
            assert input_text is not None
            obj = json.loads(input_text)
            if obj.get("kind") == self.conflict_on_kind:
                return CommandResult(1, stderr="Error from server (AlreadyExists): object exists")
            self.created.append(obj)
            return CommandResult(0, "{}")
        if "get" in command and "-o" in command and command[-1] == "json":
            pod = {
                "status": {
                    "phase": self.phase,
                    "containerStatuses": [{"state": {"terminated": {"exitCode": 0}}}],
                }
            }
            return CommandResult(0, json.dumps(pod))
        if "get" in command:
            return CommandResult(1, stderr="Error from server (NotFound): object not found")
        if "delete" in command:
            self.deleted.append(command[command.index("delete") + 2])
            return CommandResult(0, "{}")
        return CommandResult(0, "")


def _launcher(tmp_path: Path, runner: FakeKubectl) -> KubernetesSandboxLauncher:
    template = Path(__file__).resolve().parents[1] / "deploy" / "kubernetes" / "browser-sandbox-pod.yaml"
    return KubernetesSandboxLauncher(
        namespace="agentproof-browser-sandboxes",
        image_digest=IMAGE,
        runner=runner,
        pod_template=template,
        max_runtime_seconds=2,
        poll_interval_seconds=0.001,
        cleanup_timeout_seconds=0.2,
    )


def test_per_job_launcher_injects_only_deployment_owned_values_and_cleans_up(tmp_path: Path) -> None:
    runner = FakeKubectl()
    result = _launcher(tmp_path, runner).execute(run_id=RUN_ID, capability=CAPABILITY)

    assert result.exit_code == 0
    assert result.phase == "Succeeded"
    assert result.pod_name == f"agentproof-browser-{RUN_ID}"
    secret, pod = runner.created
    assert secret["kind"] == "Secret"
    assert secret["data"]["capability"]
    assert pod["metadata"]["name"] == result.pod_name
    assert pod["metadata"]["labels"]["agentproof.io/run-sandbox"] == "true"
    assert pod["spec"]["containers"][0]["image"] == IMAGE
    assert pod["spec"]["containers"][0]["command"] == ["/opt/agentproof/bin/one-job"]
    assert pod["spec"]["volumes"][-1]["secret"]["secretName"] == f"agentproof-run-{RUN_ID}"
    assert runner.deleted == ["agentproof-browser-" + RUN_ID, "agentproof-run-" + RUN_ID]
    assert all(CAPABILITY.decode() not in (payload or "") for _, payload in runner.calls)


def test_launcher_cleans_up_when_cancelled(tmp_path: Path) -> None:
    runner = FakeKubectl()
    with pytest.raises(SandboxCancelled):
        _launcher(tmp_path, runner).execute(
            run_id=RUN_ID,
            capability=CAPABILITY,
            cancelled=lambda: True,
        )
    assert runner.deleted == ["agentproof-browser-" + RUN_ID, "agentproof-run-" + RUN_ID]


def test_launcher_cleans_up_when_lease_is_lost(tmp_path: Path) -> None:
    runner = FakeKubectl()
    with pytest.raises(SandboxLeaseLost):
        _launcher(tmp_path, runner).execute(
            run_id=RUN_ID,
            capability=CAPABILITY,
            lease_valid=lambda: False,
        )
    assert runner.deleted == ["agentproof-browser-" + RUN_ID, "agentproof-run-" + RUN_ID]


@pytest.mark.parametrize("run_id", ["../escape", "A" * 32, "b" * 31, "b" * 33])
def test_run_id_is_strictly_validated(tmp_path: Path, run_id: str) -> None:
    with pytest.raises(ValueError):
        _launcher(tmp_path, FakeKubectl()).execute(run_id=run_id, capability=CAPABILITY)


@pytest.mark.parametrize("image", ["latest", "registry/x:tag", "registry/x@sha256:abc"])
def test_mutable_or_invalid_images_are_rejected(image: str) -> None:
    with pytest.raises(ValueError):
        KubernetesSandboxLauncher(namespace="sandbox", image_digest=image)


def test_lease_and_cancel_callbacks_fail_closed(tmp_path: Path) -> None:
    runner = FakeKubectl()
    with pytest.raises(RuntimeError):
        _launcher(tmp_path, runner).execute(
            run_id=RUN_ID,
            capability=CAPABILITY,
            lease_valid=lambda: (_ for _ in ()).throw(RuntimeError("lease store unavailable")),
        )
    assert runner.deleted == ["agentproof-browser-" + RUN_ID, "agentproof-run-" + RUN_ID]


def test_async_launcher_waits_for_cleanup_before_propagating_cancellation(tmp_path: Path) -> None:
    runner = FakeKubectl(phase="Pending")
    launcher = _launcher(tmp_path, runner)

    async def scenario() -> None:
        operation = asyncio.create_task(
            launcher.execute_async(run_id=RUN_ID, capability=CAPABILITY)
        )
        await asyncio.sleep(0.02)
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation

    asyncio.run(scenario())
    assert runner.deleted == ["agentproof-browser-" + RUN_ID, "agentproof-run-" + RUN_ID]


def test_conflicting_secret_is_never_deleted_by_a_second_launcher(tmp_path: Path) -> None:
    runner = FakeKubectl(conflict_on_kind="Secret")
    from agentproof.kubernetes_sandbox import SandboxResourceConflict

    with pytest.raises(SandboxResourceConflict):
        _launcher(tmp_path, runner).execute(run_id=RUN_ID, capability=CAPABILITY)
    assert runner.deleted == []


def test_pod_conflict_cleans_only_the_secret_created_by_this_run(tmp_path: Path) -> None:
    runner = FakeKubectl(conflict_on_kind="Pod")
    from agentproof.kubernetes_sandbox import SandboxResourceConflict

    with pytest.raises(SandboxResourceConflict):
        _launcher(tmp_path, runner).execute(run_id=RUN_ID, capability=CAPABILITY)
    assert runner.deleted == ["agentproof-run-" + RUN_ID]
