"""Single-process browser worker orchestration for the local prototype."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol, Literal
from urllib.parse import urlparse

from agentproof.browser_runs import BrowserRun, BrowserRunStatus
from agentproof.browser_runtime import BrowserActionResult, BrowserRunStoreProtocol, PolicyGatedBrowserRuntime
from agentproof.models import DecisionStatus
from agentproof.policy import policy_revision_digest


class BrowserWorkerRunStoreProtocol(BrowserRunStoreProtocol, Protocol):
    """Run-store operations required by the worker lifecycle."""

    def get_run(self, tenant_id: str, run_id: str) -> BrowserRun | None: ...

    def transition(
        self, tenant_id: str, run_id: str, target: BrowserRunStatus, *,
        error: str | None = None,
    ) -> BrowserRun: ...

    def pause_for_approval(
        self, tenant_id: str, run_id: str, payload: dict[str, object]
    ) -> BrowserRun: ...


@dataclass(frozen=True, slots=True)
class BrowserStep:
    """One supported read-only browser step."""

    action: Literal["navigate", "read_page"]
    url: str | None = None

    def __post_init__(self) -> None:
        if self.action not in {"navigate", "read_page"}:
            raise ValueError("unsupported browser step action")
        if self.action == "navigate":
            if not isinstance(self.url, str) or not self.url.strip():
                raise ValueError("navigate steps require a non-empty URL")
        elif self.url is not None:
            raise ValueError("read_page steps must not include a URL")


class BrowserWorker:
    """Execute a bounded read-only plan for one already-created browser run.

    This is an execution primitive. It can use SQLite or PostgreSQL run stores;
    queue leasing and browser process isolation are separate responsibilities.
    It coordinates durable run state, per-action policy checks, budgets, and events.
    """

    def __init__(
        self,
        run_store: BrowserWorkerRunStoreProtocol,
        runtime: PolicyGatedBrowserRuntime,
        *,
        tenant_id: str,
        run_id: str,
    ) -> None:
        if runtime.run_store is not run_store:
            raise ValueError("runtime must be connected to the same run_store")
        if runtime.tenant_id != tenant_id or runtime.run_id != run_id:
            raise ValueError("runtime tenant/run identity does not match worker")
        self.run_store = run_store
        self.runtime = runtime
        self.tenant_id = tenant_id
        self.run_id = run_id

    async def execute(
        self,
        steps: tuple[BrowserStep, ...],
        *,
        plan_digest: str | None = None,
        manifest_digest: str | None = None,
    ) -> BrowserRun:
        if not steps or len(steps) > 100:
            raise ValueError("a browser plan must contain between 1 and 100 steps")
        if steps[0].action != "navigate":
            raise ValueError("the first browser plan step must be navigate")
        for name, digest in (("plan_digest", plan_digest), ("manifest_digest", manifest_digest)):
            if digest is not None and (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(char not in "0123456789abcdef" for char in digest)
            ):
                raise ValueError(f"{name} must be a lowercase SHA-256 digest")

        run = self.run_store.get_run(self.tenant_id, self.run_id)
        if run is None:
            raise KeyError("browser run not found")
        if run.status is BrowserRunStatus.CANCELLED:
            return run
        if run.status is not BrowserRunStatus.QUEUED:
            raise ValueError("browser worker can only start a queued run")

        self.run_store.transition(
            self.tenant_id, self.run_id, BrowserRunStatus.RUNNING
        )
        try:
            await self.runtime.start()
            for index, step in enumerate(steps):
                current = self.run_store.get_run(self.tenant_id, self.run_id)
                if current is None:
                    raise RuntimeError("browser run disappeared")
                if current.cancel_requested:
                    return self.run_store.transition(
                        self.tenant_id, self.run_id, BrowserRunStatus.CANCELLED
                    )

                self.run_store.append_event(
                    self.tenant_id,
                    self.run_id,
                    "worker.step_started",
                    {"index": index, "action": step.action},
                )
                result: BrowserActionResult
                if step.action == "navigate":
                    if step.url is None:
                        raise ValueError("navigate step is missing its URL")
                    result = await self.runtime.navigate(step.url)
                else:
                    result = await self.runtime.read_page()

                if result.decision.status is DecisionStatus.REQUIRE_APPROVAL:
                    current_url = step.url if step.action == "navigate" else self.runtime.page.url
                    resource = urlparse(current_url or "").hostname
                    if not resource:
                        raise RuntimeError("approval checkpoint has no canonical browser resource")
                    policy_action = (
                        "browser.navigate" if step.action == "navigate" else "browser.read"
                    )
                    policy_revision = policy_revision_digest(self.runtime.engine.policy)
                    checkpoint: dict[str, object] = {
                        "index": index, "action": policy_action, "resource": resource,
                        "plan_digest": plan_digest, "manifest_digest": manifest_digest,
                        "policy_revision": policy_revision,
                    }
                    return self.run_store.pause_for_approval(
                        self.tenant_id, self.run_id, checkpoint
                    )

                if not result.executed:
                    return self.run_store.transition(
                        self.tenant_id,
                        self.run_id,
                        BrowserRunStatus.FAILED,
                        error="policy_denied",
                    )

                self.run_store.append_event(
                    self.tenant_id,
                    self.run_id,
                    "worker.step_completed",
                    {"index": index, "action": step.action},
                )

            current = self.run_store.get_run(self.tenant_id, self.run_id)
            if current is None:
                raise RuntimeError("browser run disappeared")
            target = (
                BrowserRunStatus.CANCELLED
                if current.cancel_requested
                else BrowserRunStatus.SUCCEEDED
            )
            return self.run_store.transition(self.tenant_id, self.run_id, target)
        except asyncio.CancelledError:
            current = self.run_store.get_run(self.tenant_id, self.run_id)
            if current is not None and current.status in {
                BrowserRunStatus.QUEUED, BrowserRunStatus.RUNNING
            }:
                target = (
                    BrowserRunStatus.CANCELLED
                    if current.cancel_requested
                    else BrowserRunStatus.FAILED
                )
                self.run_store.transition(
                    self.tenant_id, self.run_id, target,
                    error=None if target is BrowserRunStatus.CANCELLED else "worker_interrupted",
                )
                self.run_store.append_event(
                    self.tenant_id, self.run_id, "worker.execution_interrupted",
                    {"reason": "lease_or_admission_lost"},
                )
            raise
        except Exception as exc:
            current = self.run_store.get_run(self.tenant_id, self.run_id)
            if current is None or current.status in {
                BrowserRunStatus.SUCCEEDED,
                BrowserRunStatus.FAILED,
                BrowserRunStatus.CANCELLED,
                BrowserRunStatus.AWAITING_APPROVAL,
            }:
                raise
            target = (
                BrowserRunStatus.CANCELLED
                if current.cancel_requested
                else BrowserRunStatus.FAILED
            )
            return self.run_store.transition(
                self.tenant_id,
                self.run_id,
                target,
                error=type(exc).__name__,
            )
