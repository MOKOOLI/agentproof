from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from agentproof.browser_runtime import PolicyGatedBrowserRuntime
from agentproof.engine import AgentProof
from agentproof.models import DecisionStatus, Principal
from agentproof.policy import Policy, PolicyRule, RuleEffect


class FakeRequest:
    def __init__(self, url: str) -> None:
        self.url = url


class FakeRoute:
    def __init__(self, url: str) -> None:
        self.request = FakeRequest(url)
        self.aborted = False
        self.continued = False

    async def abort(self, reason: str) -> None:
        self.aborted = True

    async def continue_(self) -> None:
        self.continued = True


class FakeLocator:
    def __init__(self, timeouts: list[int | None]) -> None:
        self.timeouts = timeouts

    async def inner_text(self, *, timeout: int | None = None) -> str:
        self.timeouts.append(timeout)
        return "visible page text " * 20


class FakePage:
    def __init__(self) -> None:
        self.url = "about:blank"
        self.route_handler: Callable[[Any], Awaitable[None]] | None = None
        self.goto_calls: list[str] = []
        self.goto_timeouts: list[int] = []
        self.read_timeouts: list[int | None] = []

    async def route(
        self, pattern: str, handler: Callable[[Any], Awaitable[None]]
    ) -> None:
        assert pattern == "**/*"
        self.route_handler = handler

    async def goto(self, url: str, *, wait_until: str, timeout: int) -> Any:
        assert self.route_handler is not None
        route = FakeRoute(url)
        await self.route_handler(route)
        if route.aborted:
            raise RuntimeError("request blocked by browser egress guard")
        self.goto_calls.append(url)
        self.goto_timeouts.append(timeout)
        self.url = url
        return None

    async def title(self) -> str:
        return "Example page"

    def locator(self, selector: str) -> FakeLocator:
        assert selector == "body"
        return FakeLocator(self.read_timeouts)


def make_engine(
    navigation_effect: RuleEffect = RuleEffect.ALLOW,
    read_effect: RuleEffect = RuleEffect.ALLOW,
) -> AgentProof:
    return AgentProof(
        Policy(
            rules=(
                PolicyRule(
                    id="browser-navigation",
                    effect=navigation_effect,
                    action="browser.navigate",
                    resource="www.example.com",
                    agents=("research-agent",),
                    principals=("user-1",),
                ),
                PolicyRule(
                    id="browser-read",
                    effect=read_effect,
                    action="browser.read",
                    resource="www.example.com",
                    agents=("research-agent",),
                    principals=("user-1",),
                ),
            )
        )
    )


def make_runtime(
    *,
    navigation_effect: RuleEffect = RuleEffect.ALLOW,
    read_effect: RuleEffect = RuleEffect.ALLOW,
) -> tuple[PolicyGatedBrowserRuntime, FakePage]:
    page = FakePage()
    runtime = PolicyGatedBrowserRuntime(
        page,
        make_engine(navigation_effect, read_effect),
        agent_id="research-agent",
        principal=Principal("user-1"),
        allowed_domains=("www.example.com",),
        max_text_chars=80,
    )
    return runtime, page


def test_navigation_requires_explicit_policy_allow() -> None:
    runtime, page = make_runtime(navigation_effect=RuleEffect.DENY)

    async def run():
        await runtime.start()
        return await runtime.navigate("https://www.example.com/research")

    result = asyncio.run(run())
    assert result.executed is False
    assert result.decision.status is DecisionStatus.DENY
    assert page.goto_calls == []


def test_require_approval_is_fail_closed() -> None:
    runtime, page = make_runtime(navigation_effect=RuleEffect.REQUIRE_APPROVAL)

    async def run():
        await runtime.start()
        return await runtime.navigate("https://www.example.com/research")

    result = asyncio.run(run())
    assert result.executed is False
    assert result.decision.status is DecisionStatus.REQUIRE_APPROVAL
    assert page.goto_calls == []


def test_navigation_and_read_are_authorized_independently_and_text_is_bounded() -> None:
    runtime, page = make_runtime()

    async def run():
        await runtime.start()
        navigation = await runtime.navigate("https://www.example.com/research")
        reading = await runtime.read_page()
        return navigation, reading

    navigation, reading = asyncio.run(run())
    assert navigation.executed is True
    assert navigation.output == {
        "url": "https://www.example.com/research",
        "title": "Example page",
    }
    assert reading.executed is True
    assert len(reading.output["text"]) == 80
    assert page.goto_calls == ["https://www.example.com/research"]


def test_redirect_or_subresource_to_non_allowlisted_host_is_blocked() -> None:
    runtime, page = make_runtime()

    async def run():
        await runtime.start()
        route = FakeRoute("https://attacker.example/collect")
        await page.route_handler(route)
        return route

    route = asyncio.run(run())
    assert route.aborted is True
    assert route.continued is False


@pytest.mark.parametrize(
    "url",
    [
        "http://www.example.com/",
        "https://evil.example/",
        "https://www.example.com:8443/",
        "https://user:pass@www.example.com/",
    ],
)
def test_navigation_rejects_urls_outside_https_exact_host_allowlist(url: str) -> None:
    runtime, _ = make_runtime()

    async def run():
        await runtime.start()
        return await runtime.navigate(url)

    with pytest.raises(ValueError, match="allowlist"):
        asyncio.run(run())


def test_wildcard_and_ip_domains_are_rejected() -> None:
    page = FakePage()
    engine = make_engine()
    with pytest.raises(ValueError, match="exact lowercase"):
        PolicyGatedBrowserRuntime(
            page,
            engine,
            agent_id="research-agent",
            principal=Principal("user-1"),
            allowed_domains=("*.example.com",),
        )
    with pytest.raises(ValueError, match="IP addresses"):
        PolicyGatedBrowserRuntime(
            page,
            engine,
            agent_id="research-agent",
            principal=Principal("user-1"),
            allowed_domains=("127.0.0.1",),
        )


def test_runtime_requires_network_guard_before_actions() -> None:
    runtime, _ = make_runtime()
    with pytest.raises(RuntimeError, match="start"):
        asyncio.run(runtime.navigate("https://www.example.com/"))


def test_runtime_records_redacted_events_and_consumes_durable_action_budget(tmp_path) -> None:
    from agentproof.browser_runs import BrowserRunStatus, SQLiteBrowserRunStore

    store = SQLiteBrowserRunStore(tmp_path / "runtime-runs.sqlite")
    run = store.create_run(
        "tenant-a", "user-1", "web-research", "1.0.0", max_actions=2, max_page_chars=40
    )
    store.transition("tenant-a", run.run_id, BrowserRunStatus.RUNNING)
    page = FakePage()
    runtime = PolicyGatedBrowserRuntime(
        page,
        make_engine(),
        agent_id="research-agent",
        principal=Principal("user-1"),
        allowed_domains=("www.example.com",),
        max_text_chars=80,
        run_store=store,
        tenant_id="tenant-a",
        run_id=run.run_id,
    )

    async def execute():
        await runtime.start()
        navigation = await runtime.navigate("https://www.example.com/private/path")
        reading = await runtime.read_page()
        return navigation, reading

    navigation, reading = asyncio.run(execute())
    stored = store.get_run("tenant-a", run.run_id)
    events = store.list_events("tenant-a", run.run_id)

    assert navigation.executed is True
    assert reading.executed is True
    assert stored.actions_used == 2
    assert any(event.event_type == "browser.navigation_completed" for event in events)
    read_event = next(event for event in events if event.event_type == "browser.page_read")
    assert read_event.payload["characters_returned"] == 40
    assert len(reading.output["text"]) == 40
    assert "private/path" not in read_event.payload_json
    assert "visible page text" not in read_event.payload_json


def test_denied_browser_action_is_recorded_without_consuming_budget(tmp_path) -> None:
    from agentproof.browser_runs import BrowserRunStatus, SQLiteBrowserRunStore

    store = SQLiteBrowserRunStore(tmp_path / "denied-runs.sqlite")
    run = store.create_run("tenant-a", "user-1", "web-research", "1.0.0")
    store.transition("tenant-a", run.run_id, BrowserRunStatus.RUNNING)
    runtime, _ = make_runtime(navigation_effect=RuleEffect.DENY)
    runtime.run_store = store
    runtime.tenant_id = "tenant-a"
    runtime.run_id = run.run_id

    async def execute():
        await runtime.start()
        return await runtime.navigate("https://www.example.com/research")

    result = asyncio.run(execute())
    stored = store.get_run("tenant-a", run.run_id)
    events = store.list_events("tenant-a", run.run_id)

    assert result.executed is False
    assert stored.actions_used == 0
    policy_event = next(event for event in events if event.event_type == "browser.policy_decision")
    assert policy_event.payload["decision"] == "DENY"


def test_durable_action_budget_exhaustion_stops_before_page_read(tmp_path) -> None:
    from agentproof.browser_runs import BrowserRunStatus, SQLiteBrowserRunStore

    store = SQLiteBrowserRunStore(tmp_path / "budget-runs.sqlite")
    run = store.create_run(
        "tenant-a", "user-1", "web-research", "1.0.0", max_actions=1
    )
    store.transition("tenant-a", run.run_id, BrowserRunStatus.RUNNING)
    page = FakePage()
    runtime = PolicyGatedBrowserRuntime(
        page,
        make_engine(),
        agent_id="research-agent",
        principal=Principal("user-1"),
        allowed_domains=("www.example.com",),
        run_store=store,
        tenant_id="tenant-a",
        run_id=run.run_id,
    )

    async def execute():
        await runtime.start()
        await runtime.navigate("https://www.example.com/")
        return await runtime.read_page()

    with pytest.raises(RuntimeError, match="action budget exhausted"):
        asyncio.run(execute())

    stored = store.get_run("tenant-a", run.run_id)
    events = store.list_events("tenant-a", run.run_id)
    assert stored.actions_used == 1
    assert not any(event.event_type == "browser.page_read" for event in events)


def test_runtime_requires_run_identity_when_run_store_is_configured(tmp_path) -> None:
    from agentproof.browser_runs import SQLiteBrowserRunStore

    page = FakePage()
    store = SQLiteBrowserRunStore(tmp_path / "identity-runs.sqlite")
    with pytest.raises(ValueError, match="supplied together"):
        PolicyGatedBrowserRuntime(
            page,
            make_engine(),
            agent_id="research-agent",
            principal=Principal("user-1"),
            allowed_domains=("www.example.com",),
            run_store=store,
            tenant_id="tenant-a",
        )


def test_runtime_caps_navigation_and_read_timeouts_to_remaining_run_budget(tmp_path) -> None:
    from datetime import UTC, datetime, timedelta

    from agentproof.browser_runs import BrowserRunStatus, SQLiteBrowserRunStore

    store = SQLiteBrowserRunStore(tmp_path / "deadline-runs.sqlite")
    run = store.create_run(
        "tenant-a",
        "user-1",
        "web-research",
        "1.0.0",
        max_duration_seconds=20,
    )
    with store._connect() as connection:
        connection.execute(
            "UPDATE agentproof_browser_runs SET created_at = ? WHERE run_id = ?",
            ((datetime.now(UTC) - timedelta(seconds=15)).isoformat(), run.run_id),
        )
    store.transition("tenant-a", run.run_id, BrowserRunStatus.RUNNING)
    page = FakePage()
    runtime = PolicyGatedBrowserRuntime(
        page,
        make_engine(),
        agent_id="research-agent",
        principal=Principal("user-1"),
        allowed_domains=("www.example.com",),
        navigation_timeout_ms=45_000,
        read_timeout_ms=10_000,
        run_store=store,
        tenant_id="tenant-a",
        run_id=run.run_id,
    )

    async def execute():
        await runtime.start()
        await runtime.navigate("https://www.example.com/")
        await runtime.read_page()

    asyncio.run(execute())

    assert 1 <= page.goto_timeouts[0] < 10_000
    assert 1 <= page.read_timeouts[0] < 10_000


def test_runtime_refuses_operation_after_run_deadline(tmp_path) -> None:
    from datetime import UTC, datetime, timedelta

    from agentproof.browser_runs import BrowserRunStatus, SQLiteBrowserRunStore

    store = SQLiteBrowserRunStore(tmp_path / "expired-runs.sqlite")
    run = store.create_run(
        "tenant-a", "user-1", "web-research", "1.0.0", max_duration_seconds=1
    )
    with store._connect() as connection:
        connection.execute(
            "UPDATE agentproof_browser_runs SET created_at = ? WHERE run_id = ?",
            ((datetime.now(UTC) - timedelta(seconds=3)).isoformat(), run.run_id),
        )
    store.transition("tenant-a", run.run_id, BrowserRunStatus.RUNNING)
    page = FakePage()
    runtime = PolicyGatedBrowserRuntime(
        page,
        make_engine(),
        agent_id="research-agent",
        principal=Principal("user-1"),
        allowed_domains=("www.example.com",),
        run_store=store,
        tenant_id="tenant-a",
        run_id=run.run_id,
    )

    async def execute():
        await runtime.start()
        await runtime.navigate("https://www.example.com/")

    with pytest.raises(RuntimeError, match="duration budget exhausted"):
        asyncio.run(execute())

    assert page.goto_calls == []
