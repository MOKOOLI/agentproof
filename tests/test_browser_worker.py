from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from agentproof.browser_runs import BrowserRunStatus, SQLiteBrowserRunStore
from agentproof.browser_runtime import PolicyGatedBrowserRuntime
from agentproof.browser_worker import BrowserStep, BrowserWorker
from agentproof.engine import AgentProof
from agentproof.models import Principal
from agentproof.policy import Policy, PolicyRule, RuleEffect


class FakeRequest:
    def __init__(self, url: str) -> None:
        self.url = url


class FakeRoute:
    def __init__(self, url: str) -> None:
        self.request = FakeRequest(url)
        self.aborted = False

    async def abort(self, reason: str) -> None:
        self.aborted = True

    async def continue_(self) -> None:
        return None


class FakeLocator:
    async def inner_text(self, *, timeout: int | None = None) -> str:
        return "example research result"


class FakePage:
    def __init__(self) -> None:
        self.url = "about:blank"
        self.handler: Callable[[Any], Awaitable[None]] | None = None
        self.goto_calls: list[str] = []

    async def route(
        self, pattern: str, handler: Callable[[Any], Awaitable[None]]
    ) -> None:
        self.handler = handler

    async def goto(self, url: str, *, wait_until: str, timeout: int) -> Any:
        assert self.handler is not None
        route = FakeRoute(url)
        await self.handler(route)
        if route.aborted:
            raise RuntimeError("egress blocked")
        self.url = url
        self.goto_calls.append(url)
        return None

    async def title(self) -> str:
        return "Example"

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator()


def make_engine(navigation: RuleEffect, reading: RuleEffect) -> AgentProof:
    return AgentProof(
        Policy(
            rules=(
                PolicyRule(
                    id="allow-or-deny-navigation",
                    effect=navigation,
                    action="browser.navigate",
                    resource="www.example.com",
                    agents=("research-agent",),
                    principals=("user-1",),
                ),
                PolicyRule(
                    id="allow-or-deny-read",
                    effect=reading,
                    action="browser.read",
                    resource="www.example.com",
                    agents=("research-agent",),
                    principals=("user-1",),
                ),
            )
        )
    )


def setup_worker(tmp_path, navigation=RuleEffect.ALLOW, reading=RuleEffect.ALLOW, max_actions=2):
    store = SQLiteBrowserRunStore(tmp_path / "worker.sqlite")
    run = store.create_run(
        "tenant-a",
        "user-1",
        "web-research",
        "1.0.0",
        max_actions=max_actions,
    )
    page = FakePage()
    runtime = PolicyGatedBrowserRuntime(
        page,
        make_engine(navigation, reading),
        agent_id="research-agent",
        principal=Principal("user-1"),
        allowed_domains=("www.example.com",),
        run_store=store,
        tenant_id="tenant-a",
        run_id=run.run_id,
    )
    return store, run, page, BrowserWorker(
        store, runtime, tenant_id="tenant-a", run_id=run.run_id
    )


def test_worker_executes_only_policy_allowed_steps_and_completes_run(tmp_path) -> None:
    store, run, page, worker = setup_worker(tmp_path)
    completed = asyncio.run(
        worker.execute(
            (
                BrowserStep("navigate", "https://www.example.com/research"),
                BrowserStep("read_page"),
            )
        )
    )

    assert completed.status is BrowserRunStatus.SUCCEEDED
    assert completed.actions_used == 2
    assert page.goto_calls == ["https://www.example.com/research"]
    events = store.list_events("tenant-a", run.run_id)
    assert sum(event.event_type == "worker.step_completed" for event in events) == 2


def test_worker_pauses_when_policy_requires_approval(tmp_path) -> None:
    store, run, page, worker = setup_worker(
        tmp_path, navigation=RuleEffect.REQUIRE_APPROVAL
    )
    paused = asyncio.run(
        worker.execute((BrowserStep("navigate", "https://www.example.com/"),))
    )

    assert paused.status is BrowserRunStatus.AWAITING_APPROVAL
    assert paused.actions_used == 0
    assert page.goto_calls == []
    events = store.list_events("tenant-a", run.run_id)
    assert any(event.event_type == "worker.approval_required" for event in events)


def test_worker_fails_closed_when_policy_denies_action(tmp_path) -> None:
    store, run, page, worker = setup_worker(
        tmp_path, navigation=RuleEffect.DENY
    )
    failed = asyncio.run(
        worker.execute((BrowserStep("navigate", "https://www.example.com/"),))
    )

    assert failed.status is BrowserRunStatus.FAILED
    assert failed.error == "policy_denied"
    assert failed.actions_used == 0
    assert page.goto_calls == []


def test_worker_honors_cancelled_queued_run_without_starting_browser(tmp_path) -> None:
    store, run, page, worker = setup_worker(tmp_path)
    store.request_cancel("tenant-a", run.run_id)

    cancelled = asyncio.run(
        worker.execute((BrowserStep("navigate", "https://www.example.com/"),))
    )

    assert cancelled.status is BrowserRunStatus.CANCELLED
    assert page.goto_calls == []


def test_worker_rejects_invalid_plans_and_step_actions() -> None:
    with pytest.raises(ValueError, match="unsupported"):
        BrowserStep("click")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="URL"):
        BrowserStep("navigate")
    with pytest.raises(ValueError, match="must not include"):
        BrowserStep("read_page", "https://www.example.com/")
