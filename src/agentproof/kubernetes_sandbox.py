"""Fail-closed per-run Kubernetes browser sandbox launcher.

This adapter deliberately uses a fixed kubectl command surface and a
deployment-owned Pod template. Job payloads never control images, commands,
environment, volumes, namespace, or Kubernetes object names.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable, Sequence
from typing import Protocol

import yaml


_RUN_ID = re.compile(r"^[a-f0-9]{32}$")
_NAMESPACE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_IMAGE_DIGEST = re.compile(r"^.+@sha256:[a-f0-9]{64}$")


class SandboxError(RuntimeError):
    """Base class for sandbox lifecycle failures."""


class SandboxResourceConflict(SandboxError):
    """Raised when a deterministic per-run Kubernetes object already exists."""


class SandboxCancelled(SandboxError):
    """Raised when the trusted run state requests cancellation."""


class SandboxLeaseLost(SandboxError):
    """Raised when the worker no longer owns the run lease."""


class SandboxExecutionFailed(SandboxError):
    """Raised when the one-job container exits unsuccessfully."""


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


class CommandRunner(Protocol):
    def __call__(
        self,
        args: Sequence[str],
        *,
        input_text: str | None,
        timeout: float,
    ) -> CommandResult: ...


class KubectlRunner:
    """Run kubectl without a shell and with bounded subprocess lifetime."""

    def __init__(self, executable: str = "kubectl") -> None:
        if not isinstance(executable, str) or not executable.strip():
            raise ValueError("kubectl executable must be a non-empty string")
        self.executable = executable

    def __call__(
        self,
        args: Sequence[str],
        *,
        input_text: str | None,
        timeout: float,
    ) -> CommandResult:
        completed = subprocess.run(
            [self.executable, *args],
            input=input_text,
            text=True,
            capture_output=True,
            check=False,
            shell=False,
            timeout=timeout,
        )
        return CommandResult(completed.returncode, completed.stdout, completed.stderr)


@dataclass(frozen=True, slots=True)
class SandboxResult:
    run_id: str
    pod_name: str
    exit_code: int
    phase: str


class KubernetesSandboxLauncher:
    """Create, supervise, and always clean up one disposable Pod per run.

    The namespace must already be deployment-created and labelled
    agentproof.io/network-zone=browser-sandboxes. The cluster must enforce
    the corresponding NetworkPolicies and admission policy.
    """

    def __init__(
        self,
        *,
        namespace: str,
        image_digest: str,
        runner: CommandRunner | None = None,
        pod_template: Path | str | None = None,
        max_runtime_seconds: float = 300,
        poll_interval_seconds: float = 0.5,
        command_timeout_seconds: float = 15,
        cleanup_timeout_seconds: float = 10,
    ) -> None:
        if not isinstance(namespace, str) or not _NAMESPACE.fullmatch(namespace):
            raise ValueError("namespace must be a valid Kubernetes DNS label")
        if not isinstance(image_digest, str) or not _IMAGE_DIGEST.fullmatch(image_digest):
            raise ValueError("image_digest must be pinned to a lowercase SHA-256 digest")
        for name, value, maximum in (
            ("max_runtime_seconds", max_runtime_seconds, 3600),
            ("poll_interval_seconds", poll_interval_seconds, 10),
            ("command_timeout_seconds", command_timeout_seconds, 120),
            ("cleanup_timeout_seconds", cleanup_timeout_seconds, 60),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= maximum:
                raise ValueError(f"{name} must be greater than zero and at most {maximum}")
        self.namespace = namespace
        self.image_digest = image_digest
        self.runner = runner or KubectlRunner()
        # Keep the trusted template inside the installed wheel; deployments may
        # still provide an explicitly reviewed replacement path.
        default_template = Path(__file__).with_name("browser-sandbox-pod.yaml")
        self.pod_template = Path(pod_template) if pod_template is not None else default_template
        self.max_runtime_seconds = float(max_runtime_seconds)
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.command_timeout_seconds = float(command_timeout_seconds)
        self.cleanup_timeout_seconds = float(cleanup_timeout_seconds)

    @staticmethod
    def _object_name(run_id: str) -> tuple[str, str]:
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            raise ValueError("run_id must be exactly 32 lowercase hexadecimal characters")
        return f"agentproof-browser-{run_id}", f"agentproof-run-{run_id}"

    def _kubectl(
        self,
        args: Sequence[str],
        *,
        input_text: str | None = None,
        timeout: float | None = None,
        allow_not_found: bool = False,
    ) -> CommandResult:
        result = self.runner(
            args,
            input_text=input_text,
            timeout=timeout or self.command_timeout_seconds,
        )
        if result.returncode != 0 and "AlreadyExists" in result.stderr:
            raise SandboxResourceConflict("sandbox resource name is already in use")
        if result.returncode != 0 and not (allow_not_found and "NotFound" in result.stderr):
            # Never include stdout/stderr: kubectl errors may contain object data.
            raise SandboxError(f"kubectl operation failed (exit={result.returncode})")
        return result

    def _pod_object(self, pod_name: str, secret_name: str) -> dict[str, object]:
        try:
            pod = yaml.safe_load(self.pod_template.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise SandboxError("trusted browser Pod template could not be loaded") from exc
        if not isinstance(pod, dict) or pod.get("kind") != "Pod":
            raise SandboxError("trusted browser Pod template is not a Pod")
        metadata = pod.get("metadata")
        spec = pod.get("spec")
        if not isinstance(metadata, dict) or not isinstance(spec, dict):
            raise SandboxError("trusted browser Pod template is malformed")
        containers = spec.get("containers")
        if not isinstance(containers, list) or len(containers) != 1 or not isinstance(containers[0], dict):
            raise SandboxError("trusted browser Pod template must contain exactly one container")
        container = containers[0]
        if container.get("command") != ["/opt/agentproof/bin/one-job"]:
            raise SandboxError("trusted browser entrypoint does not match the fixed contract")
        if container.get("args") != ["--capability-file", "/run/agentproof/capability"]:
            raise SandboxError("trusted browser arguments do not match the fixed contract")
        if spec.get("runtimeClassName") != "gvisor" or spec.get("automountServiceAccountToken") is not False:
            raise SandboxError("trusted browser Pod template is missing mandatory isolation settings")
        metadata["name"] = pod_name
        metadata.pop("generateName", None)
        labels = metadata.setdefault("labels", {})
        if not isinstance(labels, dict):
            raise SandboxError("trusted browser Pod labels are malformed")
        labels["agentproof.io/run-sandbox"] = "true"
        labels["agentproof.io/run-id"] = pod_name.removeprefix("agentproof-browser-")
        container["image"] = self.image_digest
        volumes = spec.get("volumes")
        if not isinstance(volumes, list):
            raise SandboxError("trusted browser Pod template volumes are malformed")
        capability_volumes = [v for v in volumes if isinstance(v, dict) and v.get("name") == "capability"]
        if len(capability_volumes) != 1 or not isinstance(capability_volumes[0].get("secret"), dict):
            raise SandboxError("trusted browser Pod template has no unique capability Secret volume")
        capability_volumes[0]["secret"]["secretName"] = secret_name
        return pod

    def _create_secret(self, secret_name: str, run_id: str, capability: bytes) -> None:
        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {
                "name": secret_name,
                "labels": {
                    "app.kubernetes.io/name": "agentproof-browser",
                    "agentproof.io/run-id": run_id,
                },
            },
            "type": "Opaque",
            "data": {"capability": base64.b64encode(capability).decode("ascii")},
        }
        self._kubectl(
            ["--namespace", self.namespace, "create", "-f", "-"],
            input_text=json.dumps(secret, separators=(",", ":")),
        )

    def _read_pod(self, pod_name: str) -> dict[str, object] | None:
        result = self._kubectl(
            ["--namespace", self.namespace, "get", "pod", pod_name, "-o", "json"],
            allow_not_found=True,
        )
        if result.returncode != 0:
            return None
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise SandboxError("Kubernetes returned malformed Pod status") from exc
        if not isinstance(value, dict):
            raise SandboxError("Kubernetes returned an invalid Pod status object")
        return value

    def _delete(self, kind: str, name: str) -> None:
        base = ["--namespace", self.namespace, "delete", kind, name, "--ignore-not-found=true"]
        graceful = self.runner(
            [*base, "--wait=true", f"--timeout={self.cleanup_timeout_seconds:g}s"],
            input_text=None,
            timeout=self.cleanup_timeout_seconds + 2,
        )
        if graceful.returncode != 0:
            forced = self.runner(
                [*base, "--force", "--grace-period=0", "--wait=true", f"--timeout={self.cleanup_timeout_seconds:g}s"],
                input_text=None,
                timeout=self.cleanup_timeout_seconds + 2,
            )
            if forced.returncode != 0 and "NotFound" not in forced.stderr:
                raise SandboxError(f"could not delete sandbox {kind}")
        # A successful delete request is not sufficient: verify the object is gone.
        deadline = time.monotonic() + self.cleanup_timeout_seconds
        while time.monotonic() < deadline:
            check = self.runner(
                ["--namespace", self.namespace, "get", kind, name, "-o", "name"],
                input_text=None,
                timeout=min(self.command_timeout_seconds, 5),
            )
            if check.returncode != 0 and ("NotFound" in check.stderr or "not found" in check.stderr.lower()):
                return
            if check.returncode == 0 and not check.stdout.strip():
                return
            time.sleep(min(self.poll_interval_seconds, 0.25))
        raise SandboxError(f"sandbox {kind} cleanup could not be verified")


    async def execute_async(
        self,
        *,
        run_id: str,
        capability: bytes,
        cancelled: Callable[[], bool] | None = None,
        lease_valid: Callable[[], bool] | None = None,
    ) -> SandboxResult:
        """Async-worker adapter; cancellation waits for bounded Pod cleanup.

        The sync kubectl lifecycle runs in a thread so queue heartbeats remain
        live. If the worker task is cancelled (for example after lease loss),
        a thread-safe cancellation signal is raised and this coroutine waits
        for the bounded kubectl cleanup path before propagating cancellation.
        """
        stop_requested = threading.Event()

        def should_cancel() -> bool:
            return stop_requested.is_set() or (
                cancelled is not None and cancelled()
            )

        operation = asyncio.create_task(
            asyncio.to_thread(
                self.execute,
                run_id=run_id,
                capability=capability,
                cancelled=should_cancel,
                lease_valid=lease_valid,
            )
        )
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            stop_requested.set()
            cleanup_wait = (
                self.command_timeout_seconds
                + 6 * (self.cleanup_timeout_seconds + 2)
                + self.poll_interval_seconds
                + 5
            )
            try:
                await asyncio.wait_for(asyncio.shield(operation), timeout=cleanup_wait)
            except SandboxCancelled:
                pass
            except asyncio.CancelledError:
                # A repeated cancellation must not cancel the shielded operation.
                try:
                    await asyncio.wait_for(asyncio.shield(operation), timeout=cleanup_wait)
                except BaseException:
                    pass
            except BaseException:
                # The original worker cancellation remains authoritative; the
                # sync lifecycle has nevertheless completed its cleanup path.
                pass
            raise

    def execute(
        self,
        *,
        run_id: str,
        capability: bytes,
        cancelled: Callable[[], bool] | None = None,
        lease_valid: Callable[[], bool] | None = None,
    ) -> SandboxResult:
        """Run one fixed-entrypoint Pod and clean up Pod + Secret on every path."""
        pod_name, secret_name = self._object_name(run_id)
        if not isinstance(capability, bytes) or not 32 <= len(capability) <= 4096:
            raise ValueError("capability must contain between 32 and 4096 bytes")
        if cancelled is not None and not callable(cancelled):
            raise ValueError("cancelled must be callable")
        if lease_valid is not None and not callable(lease_valid):
            raise ValueError("lease_valid must be callable")

        pod_created = False
        secret_created = False
        primary_error: BaseException | None = None
        result: SandboxResult | None = None
        try:
            # Mark resources before create: an API timeout can occur after the
            # apiserver persisted the object but before kubectl received a reply.
            secret_created = True
            try:
                self._create_secret(secret_name, run_id, capability)
            except SandboxResourceConflict:
                # Never delete an object this invocation did not create.
                secret_created = False
                raise
            pod = self._pod_object(pod_name, secret_name)
            pod_created = True
            try:
                self._kubectl(
                    ["--namespace", self.namespace, "create", "-f", "-"],
                    input_text=json.dumps(pod, separators=(",", ":")),
                )
            except SandboxResourceConflict:
                pod_created = False
                raise
            deadline = time.monotonic() + self.max_runtime_seconds
            while True:
                if cancelled is not None and cancelled():
                    raise SandboxCancelled("browser run was cancelled")
                if lease_valid is not None and not lease_valid():
                    raise SandboxLeaseLost("browser worker lease is no longer valid")
                if time.monotonic() >= deadline:
                    raise TimeoutError("browser sandbox exceeded its wall-clock deadline")
                current = self._read_pod(pod_name)
                if current is None:
                    raise SandboxError("browser sandbox Pod disappeared before completion")
                status = current.get("status")
                if not isinstance(status, dict):
                    raise SandboxError("Kubernetes Pod status is missing or malformed")
                phase = status.get("phase")
                if phase == "Succeeded":
                    statuses = status.get("containerStatuses")
                    terminated: dict[str, object] | None = None
                    if isinstance(statuses, list) and statuses and isinstance(statuses[0], dict):
                        state = statuses[0].get("state")
                        if isinstance(state, dict):
                            candidate = state.get("terminated")
                            if isinstance(candidate, dict):
                                terminated = candidate
                    exit_code = terminated.get("exitCode") if terminated is not None else None
                    if exit_code != 0:
                        raise SandboxExecutionFailed("browser container did not report a successful exit")
                    result = SandboxResult(run_id, pod_name, 0, "Succeeded")
                    break
                if phase == "Failed":
                    raise SandboxExecutionFailed("browser sandbox Pod entered Failed phase")
                time.sleep(self.poll_interval_seconds)
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            cleanup_errors: list[BaseException] = []
            if pod_created:
                try:
                    self._delete("pod", pod_name)
                except BaseException as exc:
                    cleanup_errors.append(exc)
            if secret_created:
                try:
                    self._delete("secret", secret_name)
                except BaseException as exc:
                    cleanup_errors.append(exc)
            if cleanup_errors and primary_error is None:
                raise cleanup_errors[0]
            if cleanup_errors and primary_error is not None:
                # Preserve the execution failure while making cleanup failure visible.
                primary_error.add_note(
                    "Sandbox cleanup also failed: " + "; ".join(str(item) for item in cleanup_errors)
                )
        if result is None:
            raise SandboxError("sandbox exited without a terminal result")
        return result
