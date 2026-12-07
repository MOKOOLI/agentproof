"""Policy-gated, read-only browser action runtime.

This layer operates on an already-created Playwright-like page. Browser process
isolation, worker scheduling, and remote connectivity are separate deployment
responsibilities and are not implied by this module.
"""
from __future__ import annotations

import ipaddress
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlparse

from agentproof.engine import AgentProof
from agentproof.models import Decision, DecisionStatus, Principal, ToolAction


class LocatorProtocol(Protocol):
    async def inner_text(self, *, timeout: int | None = None) -> str: ...


class PageProtocol(Protocol):
    url: str

    async def route(
        self, pattern: str, handler: Callable[[Any], Awaitable[None]]
    ) -> None: ...

    async def goto(
        self, url: str, *, wait_until: str, timeout: int
    ) -> Any: ...

    async def title(self) -> str: ...

    def locator(self, selector: str) -> LocatorProtocol: ...


@dataclass(frozen=True, slots=True)
class BrowserActionResult:
    """A browser action decision and its optional read-only output."""

    decision: Decision
    executed: bool
    output: dict[str, Any] | None = None


class PolicyGatedBrowserRuntime:
    """Read-only browser operations that require an explicit ALLOW decision.

    Every navigation and page read is independently authorized. REQUIRE_APPROVAL
    is fail-closed until a separately authenticated approval service is integrated.
    Network requests are intercepted so redirects and subresources cannot leave
    the exact HTTPS hostname allowlist.
    """

    def __init__(
        self,
        page: PageProtocol,
        engine: AgentProof,
        *,
        agent_id: str,
        principal: Principal,
        allowed_domains: tuple[str, ...],
        navigation_timeout_ms: int = 45_000,
        read_timeout_ms: int = 10_000,
        max_text_chars: int = 12_000,
    ) -> None:
        if not agent_id.strip():
            raise ValueError("agent_id must be a non-empty string")
        if not allowed_domains:
            raise ValueError("at least one exact allowed domain is required")
        if not 1 <= navigation_timeout_ms <= 120_000:
            raise ValueError("navigation_timeout_ms must be between 1 and 120000")
        if not 1 <= read_timeout_ms <= 60_000:
            raise ValueError("read_timeout_ms must be between 1 and 60000")
        if not 1 <= max_text_chars <= 100_000:
            raise ValueError("max_text_chars must be between 1 and 100000")

        normalized: set[str] = set()
        for domain in allowed_domains:
            if (
                not isinstance(domain, str)
                or domain != domain.lower()
                or len(domain) > 253
                or domain.startswith(".")
                or domain.endswith(".")
                or "*" in domain
            ):
                raise ValueError("allowed domains must be exact lowercase hostnames")
            try:
                ipaddress.ip_address(domain)
            except ValueError:
                pass
            else:
                raise ValueError("IP addresses are not accepted as allowed domains")
            labels = domain.split(".")
            if len(labels) < 2 or any(
                not label
                or len(label) > 63
                or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
                for label in labels
            ):
                raise ValueError(f"invalid allowed hostname: {domain}")
            normalized.add(domain)

        self.page = page
        self.engine = engine
        self.agent_id = agent_id
        self.principal = principal
        self.allowed_domains = frozenset(normalized)
        self.navigation_timeout_ms = navigation_timeout_ms
        self.read_timeout_ms = read_timeout_ms
        self.max_text_chars = max_text_chars
        self._guard_installed = False

    async def start(self) -> None:
        """Install the outbound request guard before any controlled navigation."""
        if not self._guard_installed:
            await self.page.route("**/*", self._guard_route)
            self._guard_installed = True

    def _validate_url(self, url: str) -> str:
        parsed = urlparse(url)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("invalid URL port") from exc
        host = parsed.hostname or ""
        if (
            parsed.scheme != "https"
            or host not in self.allowed_domains
            or parsed.username is not None
            or parsed.password is not None
            or port not in (None, 443)
        ):
            raise ValueError("URL is outside the exact HTTPS hostname allowlist")
        return host

    async def _guard_route(self, route: Any) -> None:
        """Block non-HTTPS and non-allowlisted requests before network dispatch."""
        try:
            self._validate_url(route.request.url)
        except (AttributeError, TypeError, ValueError):
            await route.abort("blockedbyclient")
            return
        await route.continue_()

    def _authorize(self, action: str, host: str) -> Decision:
        request = ToolAction(
            agent=self.agent_id,
            principal=self.principal,
            action=action,
            resource=host,
            context={"browser_mode": "read_only", "domain": host},
        )
        return self.engine.authorize(request)

    async def navigate(self, url: str) -> BrowserActionResult:
        """Navigate to an allowlisted HTTPS URL after policy authorization."""
        if not self._guard_installed:
            raise RuntimeError("call start() to install the browser network guard first")
        host = self._validate_url(url)
        decision = self._authorize("browser.navigate", host)
        if decision.status is not DecisionStatus.ALLOW:
            return BrowserActionResult(decision=decision, executed=False)
        await self.page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=self.navigation_timeout_ms,
        )
        final_host = self._validate_url(self.page.url)
        if final_host != host:
            raise RuntimeError("navigation changed host unexpectedly; result withheld")
        return BrowserActionResult(
            decision=decision,
            executed=True,
            output={"url": self.page.url, "title": await self.page.title()},
        )

    async def read_page(self) -> BrowserActionResult:
        """Read visible body text only after a separate browser.read decision."""
        if not self._guard_installed:
            raise RuntimeError("call start() to install the browser network guard first")
        host = self._validate_url(self.page.url)
        decision = self._authorize("browser.read", host)
        if decision.status is not DecisionStatus.ALLOW:
            return BrowserActionResult(decision=decision, executed=False)
        visible_text = await self.page.locator("body").inner_text(
            timeout=self.read_timeout_ms
        )
        return BrowserActionResult(
            decision=decision,
            executed=True,
            output={
                "url": self.page.url,
                "title": await self.page.title(),
                "text": visible_text[: self.max_text_chars],
            },
        )
