from __future__ import annotations

import asyncio
import os
from pathlib import Path
from uuid import uuid4
from collections.abc import Awaitable, Callable
from typing import Any

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from agentproof.browser_runs import BrowserRunStatus, SQLiteBrowserRunStore
from agentproof.browser_runtime import PolicyGatedBrowserRuntime
from agentproof.browser_worker import BrowserStep, BrowserWorker
from agentproof.engine import AgentProof
from agentproof.models import Principal
from agentproof.policy import Policy, PolicyRule, RuleEffect
from agentproof.postgres_browser_runs import PostgresBrowserRunStore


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
        worker.execute(
            (BrowserStep("navigate", "https://www.example.com/"),),
            plan_digest="a" * 64,
            manifest_digest="b" * 64,
        )
    )

    assert paused.status is BrowserRunStatus.AWAITING_APPROVAL
    assert paused.actions_used == 0
    assert page.goto_calls == []
    events = store.list_events("tenant-a", run.run_id)
    approval_events = [
        event for event in events if event.event_type == "worker.approval_required"
    ]
    assert len(approval_events) == 1
    checkpoint = approval_events[0].payload
    assert checkpoint["index"] == 0
    assert checkpoint["action"] == "browser.navigate"
    assert checkpoint["resource"] == "www.example.com"
    assert checkpoint["plan_digest"] == "a" * 64
    assert checkpoint["manifest_digest"] == "b" * 64
    assert isinstance(checkpoint["policy_revision"], str)
    assert len(checkpoint["policy_revision"]) == 64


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


POSTGRES_DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")


@pytest.mark.skipif(not POSTGRES_DSN, reason="PostgreSQL integration DSN not configured")
def test_worker_executes_with_postgres_run_store() -> None:
    assert POSTGRES_DSN is not None
    schema = f"agentproof_worker_{uuid4().hex[:12]}"
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(POSTGRES_DSN, options=f"-csearch_path={schema}")
    migration = (
        Path(__file__).parents[1]
        / "migrations"
        / "0001_browser_control_plane.sql"
    )
    try:
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(migration.read_text(encoding="utf-8"))
        store = PostgresBrowserRunStore(scoped_dsn)
        run = store.create_run(
            "tenant-postgres",
            "user-1",
            "web-research",
            "1.0.0",
            max_actions=2,
        )
        page = FakePage()
        runtime = PolicyGatedBrowserRuntime(
            page,
            make_engine(RuleEffect.ALLOW, RuleEffect.ALLOW),
            agent_id="research-agent",
            principal=Principal("user-1"),
            allowed_domains=("www.example.com",),
            run_store=store,
            tenant_id="tenant-postgres",
            run_id=run.run_id,
        )
        worker = BrowserWorker(
            store,
            runtime,
            tenant_id="tenant-postgres",
            run_id=run.run_id,
        )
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
        events = store.list_events("tenant-postgres", run.run_id)
        assert sum(event.event_type == "worker.step_completed" for event in events) == 2

        approval_run = store.create_run(
            "tenant-postgres", "user-1", "web-research", "1.0.0", max_actions=2
        )
        approval_page = FakePage()
        approval_runtime = PolicyGatedBrowserRuntime(
            approval_page,
            make_engine(RuleEffect.REQUIRE_APPROVAL, RuleEffect.ALLOW),
            agent_id="research-agent",
            principal=Principal("user-1"),
            allowed_domains=("www.example.com",),
            run_store=store,
            tenant_id="tenant-postgres",
            run_id=approval_run.run_id,
        )
        approval_worker = BrowserWorker(
            store, approval_runtime, tenant_id="tenant-postgres", run_id=approval_run.run_id
        )
        paused = asyncio.run(
            approval_worker.execute(
                (BrowserStep("navigate", "https://www.example.com/"),),
                plan_digest="c" * 64,
                manifest_digest="d" * 64,
            )
        )
        assert paused.status is BrowserRunStatus.AWAITING_APPROVAL
        checkpoint_events = [
            event for event in store.list_events("tenant-postgres", approval_run.run_id)
            if event.event_type == "worker.approval_required"
        ]
        assert len(checkpoint_events) == 1
        assert checkpoint_events[0].payload["plan_digest"] == "c" * 64
        assert checkpoint_events[0].payload["manifest_digest"] == "d" * 64
    finally:
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')



def test_worker_cancellation_marks_run_interrupted_and_propagates(tmp_path) -> None:
    store, run, _page, worker = setup_worker(tmp_path)
    started = asyncio.Event()

    async def blocked_navigate(_url: str):
        started.set()
        await asyncio.Event().wait()

    worker.runtime.navigate = blocked_navigate  # type: ignore[method-assign]
    async def cancel_after_start():
        task = asyncio.create_task(
            worker.execute((BrowserStep("navigate", "https://www.example.com/"),))
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_after_start())
    final = store.get_run("tenant-a", run.run_id)
    assert final is not None
    assert final.status is BrowserRunStatus.FAILED
    assert final.error == "worker_interrupted"
    assert any(
        event.event_type == "worker.execution_interrupted"
        for event in store.list_events("tenant-a", run.run_id)
    )
