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
    async def inner_text(self, *, timeout: int | None = None) -> str:
        return "visible page text " * 20


class FakePage:
    def __init__(self) -> None:
        self.url = "about:blank"
        self.route_handler: Callable[[Any], Awaitable[None]] | None = None
        self.goto_calls: list[str] = []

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
        self.url = url
        return None

    async def title(self) -> str:
        return "Example page"

    def locator(self, selector: str) -> FakeLocator:
        assert selector == "body"
        return FakeLocator()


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
