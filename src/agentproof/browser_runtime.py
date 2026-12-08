"""Policy-gated, read-only browser action runtime.

This layer operates on an already-created Playwright-like page. Browser process
isolation, worker scheduling, and remote connectivity are separate deployment
responsibilities and are not implied by this module.
"""
from __future__ import annotations

import ipaddress
import re
from datetime import UTC, datetime
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlparse

from agentproof.engine import AgentProof
from agentproof.models import Decision, DecisionStatus, Principal, ToolAction


class BrowserRunStoreProtocol(Protocol):
    """Minimal durable run-store interface consumed by the browser runtime."""

    def get_run(self, tenant_id: str, run_id: str) -> Any: ...

    def append_event(
        self, tenant_id: str, run_id: str, event_type: str, payload: Mapping[str, Any]
    ) -> Any: ...

    def consume_action_budget(self, tenant_id: str, run_id: str) -> Any: ...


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
        run_store: BrowserRunStoreProtocol | None = None,
        tenant_id: str | None = None,
        run_id: str | None = None,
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
        if (run_store is None) != (tenant_id is None or run_id is None):
            raise ValueError("run_store, tenant_id, and run_id must be supplied together")
        if run_store is not None and (
            not isinstance(tenant_id, str)
            or not tenant_id.strip()
            or not isinstance(run_id, str)
            or not run_id.strip()
        ):
            raise ValueError("tenant_id and run_id must be non-empty strings")
        if run_store is not None and tenant_id is not None and run_id is not None:
            run = run_store.get_run(tenant_id, run_id)
            if run is None:
                raise ValueError("browser run does not exist in the supplied tenant")
            max_text_chars = min(max_text_chars, run.max_page_chars)
        self.max_text_chars = max_text_chars
        self.run_store = run_store
        self.tenant_id = tenant_id
        self.run_id = run_id
        self._guard_installed = False

    async def start(self) -> None:
        """Install the outbound request guard before any controlled navigation."""
        if not self._guard_installed:
            await self.page.route("**/*", self._guard_route)
            self._guard_installed = True
            self._record_event(
                "browser.guard_installed",
                {"allowed_domains": sorted(self.allowed_domains)},
            )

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

    def _record_event(self, event_type: str, payload: Mapping[str, Any]) -> None:
        if self.run_store is not None and self.tenant_id is not None and self.run_id is not None:
            self.run_store.append_event(
                self.tenant_id, self.run_id, event_type, payload
            )

    def _bounded_timeout_ms(self, configured_timeout_ms: int) -> int:
        """Cap each Playwright operation by the run's remaining wall-clock budget."""
        if self.run_store is None or self.tenant_id is None or self.run_id is None:
            return configured_timeout_ms
        run = self.run_store.get_run(self.tenant_id, self.run_id)
        if run is None:
            raise RuntimeError("browser run no longer exists")
        created_at = datetime.fromisoformat(run.created_at)
        elapsed_seconds = (datetime.now(UTC) - created_at).total_seconds()
        remaining_ms = int((run.max_duration_seconds - elapsed_seconds) * 1000)
        if remaining_ms <= 0:
            raise TimeoutError("browser run duration budget exhausted")
        return min(configured_timeout_ms, remaining_ms)

    def _authorize_and_budget(self, action: str, host: str) -> Decision:
        decision = self._authorize(action, host)
        self._record_event(
            "browser.policy_decision",
            {
                "action": action,
                "domain": host,
                "decision": decision.status.value,
                "matched_rule_ids": list(decision.matched_rule_ids),
            },
        )
        if decision.status is DecisionStatus.ALLOW and self.run_store is not None:
            if self.tenant_id is None or self.run_id is None:
                raise RuntimeError("run identity is missing")
            self.run_store.consume_action_budget(self.tenant_id, self.run_id)
        return decision

    async def navigate(self, url: str) -> BrowserActionResult:
        """Navigate to an allowlisted HTTPS URL after policy authorization."""
        if not self._guard_installed:
            raise RuntimeError("call start() to install the browser network guard first")
        host = self._validate_url(url)
        decision = self._authorize_and_budget("browser.navigate", host)
        if decision.status is not DecisionStatus.ALLOW:
            return BrowserActionResult(decision=decision, executed=False)
        await self.page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=self._bounded_timeout_ms(self.navigation_timeout_ms),
        )
        final_host = self._validate_url(self.page.url)
        if final_host != host:
            raise RuntimeError("navigation changed host unexpectedly; result withheld")
        self._record_event(
            "browser.navigation_completed",
            {"domain": final_host},
        )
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
        decision = self._authorize_and_budget("browser.read", host)
        if decision.status is not DecisionStatus.ALLOW:
            return BrowserActionResult(decision=decision, executed=False)
        visible_text = await self.page.locator("body").inner_text(
            timeout=self._bounded_timeout_ms(self.read_timeout_ms)
        )
        self._record_event(
            "browser.page_read",
            {"domain": host, "characters_returned": min(len(visible_text), self.max_text_chars)},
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


    async def execute_resume_instruction(
        self,
        authorization: Any,
        *,
        expected_lease_owner: str,
        expected_lease_token: str | None = None,
        execution_grant: Any | None = None,
        lease_guard: Any | None = None,
    ) -> BrowserActionResult:
        """Execute one freshly authorized resume instruction in this run context.

        An approved action requires the durable one-time grant returned by
        PostgresBrowserApprovalResumeStore.consume_execution_grant. Bootstrap
        and continuation instructions require a fresh ordinary ALLOW and must
        not receive approval evidence or an execution grant. Lease fencing is
        checked by the resume executor immediately before this method; this
        method independently rechecks the grant's exact worker + lease token,
        run state, policy revision, decision, exact hostname, network guard,
        and action budget. When supplied, lease_guard is rechecked immediately
        before the browser operation to reduce the stale-worker side-effect window.
        """
        from agentproof.approval_gate import ApprovalAuthorization
        from agentproof.models import DecisionStatus
        from agentproof.manifest_policy import ManifestBoundAgentProof
        from agentproof.policy import policy_revision_digest
        from agentproof.postgres_browser_resume import ConsumedBrowserExecutionGrant
        from agentproof.resume_authorization import ResumeInstructionAuthorization
        from agentproof.resume_plan import ResumeInstruction

        if not isinstance(authorization, ResumeInstructionAuthorization):
            raise TypeError("authorization must be a ResumeInstructionAuthorization")
        if self.run_store is None or self.tenant_id is None or self.run_id is None:
            raise RuntimeError("resume execution requires a durable tenant-scoped run store")
        if (
            not isinstance(self.engine, ManifestBoundAgentProof)
            or self.engine.manifest_slug != self.agent_id
        ):
            raise PermissionError("resume runtime must enforce the pinned agent manifest identity")
        if not isinstance(expected_lease_owner, str) or not expected_lease_owner.strip():
            raise ValueError("expected_lease_owner must be a non-empty worker identity")
        instruction = authorization.instruction
        if not isinstance(instruction, ResumeInstruction):
            raise TypeError("resume authorization contains an invalid instruction")
        if (
            instruction.purpose not in {"bootstrap", "approved_action", "continuation"}
            or isinstance(instruction.step_index, bool)
            or not isinstance(instruction.step_index, int)
            or instruction.step_index < 0
            or not isinstance(instruction.resource, str)
            or not instruction.resource
        ):
            raise ValueError("resume instruction identity or purpose is malformed")
        action = (
            "browser.navigate" if instruction.action == "navigate" else
            "browser.read" if instruction.action == "read_page" else None
        )
        if action is None:
            raise ValueError("resume instruction action is unsupported")
        if policy_revision_digest(self.engine.policy) != authorization.policy_revision:
            raise PermissionError("active policy changed after resume authorization")

        if instruction.purpose == "approved_action":
            if not isinstance(authorization.approval, ApprovalAuthorization):
                raise PermissionError("approved resume action has no validated approval evidence")
            if not isinstance(execution_grant, ConsumedBrowserExecutionGrant):
                raise PermissionError("approved resume action requires a consumed durable execution grant")
            approved = authorization.approval
            grant = execution_grant
            if (
                authorization.decision.status is not DecisionStatus.REQUIRE_APPROVAL
                or approved.tenant_id != self.tenant_id
                or approved.run_id != self.run_id
                or approved.step_index != instruction.step_index
                or approved.action != action
                or approved.resource != instruction.resource
                or approved.manifest_digest != getattr(self.engine, "manifest_digest", None)
                or approved.policy_revision != authorization.policy_revision
                or grant.tenant_id != self.tenant_id
                or grant.run_id != self.run_id
                or grant.attempt_id != approved.attempt_id
                or grant.step_index != instruction.step_index
                or grant.action != action
                or grant.resource != instruction.resource
                or grant.approval_digest != approved.approval_digest
                or not isinstance(grant.checkpoint_digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", grant.checkpoint_digest)
                or not isinstance(expected_lease_token, str)
                or not expected_lease_token.strip()
                or grant.lease_owner != expected_lease_owner
                or grant.lease_token != expected_lease_token
            ):
                raise PermissionError("consumed execution grant does not match the approved resume action")
        else:
            if execution_grant is not None or authorization.approval is not None:
                raise PermissionError("approval grants cannot be reused for bootstrap or continuation")
            if authorization.decision.status is not DecisionStatus.ALLOW:
                raise PermissionError("bootstrap and continuation require a fresh ALLOW decision")

        current = self.run_store.get_run(self.tenant_id, self.run_id)
        if current is None:
            raise RuntimeError("browser run no longer exists")
        if (
            current.tenant_id != self.tenant_id
            or current.run_id != self.run_id
            or current.created_by != self.principal.id
        ):
            raise PermissionError("resume runtime run creator or identity does not match the authoritative browser run")
        if current.status.value != "running" or current.cancel_requested:
            raise RuntimeError("browser run is not active or cancellation was requested")
        if not self._guard_installed:
            raise RuntimeError("call start() to install the browser network guard first")

        navigation_url: str | None = None
        if instruction.action == "navigate":
            candidate_url = instruction.url
            if not isinstance(candidate_url, str):
                raise ValueError("navigate instruction requires a URL")
            navigation_url = candidate_url
            host = self._validate_url(navigation_url)
            if host != instruction.resource:
                raise PermissionError("resume navigation host does not match its authorized resource")
        else:
            host = self._validate_url(self.page.url)
            if host != instruction.resource:
                raise PermissionError("live page host does not match the authorized read resource")

        fresh_decision = self._authorize(action, host)
        expected_status = (
            DecisionStatus.REQUIRE_APPROVAL
            if instruction.purpose == "approved_action"
            else DecisionStatus.ALLOW
        )
        if (
            authorization.decision.status is not expected_status
            or fresh_decision.status is not expected_status
            or fresh_decision.matched_rule_ids != authorization.decision.matched_rule_ids
        ):
            raise PermissionError("fresh policy decision changed before the browser action boundary")

        self._record_event(
            "browser.policy_decision",
            {
                "action": action,
                "domain": host,
                "decision": fresh_decision.status.value,
                "matched_rule_ids": list(fresh_decision.matched_rule_ids),
                "resume_purpose": instruction.purpose,
                "step_index": instruction.step_index,
            },
        )
        self.run_store.consume_action_budget(self.tenant_id, self.run_id)
        if lease_guard is not None:
            if not callable(lease_guard) or lease_guard() is not True:
                raise PermissionError("resume queue lease is no longer active")
        latest = self.run_store.get_run(self.tenant_id, self.run_id)
        if latest is None or latest.status.value != "running" or latest.cancel_requested:
            raise RuntimeError("browser run is no longer active at the side-effect boundary")
        self._record_event(
            "worker.resume_step_started",
            {"index": instruction.step_index, "action": instruction.action,
             "purpose": instruction.purpose},
        )

        if instruction.action == "navigate":
            if navigation_url is None:
                raise RuntimeError("validated navigation URL is unexpectedly missing")
            await self.page.goto(
                navigation_url,
                wait_until="domcontentloaded",
                timeout=self._bounded_timeout_ms(self.navigation_timeout_ms),
            )
            final_host = self._validate_url(self.page.url)
            if final_host != host:
                raise RuntimeError("resume navigation changed host unexpectedly; result withheld")
            output = {"url": self.page.url, "title": await self.page.title()}
            self._record_event("browser.navigation_completed", {"domain": final_host})
        else:
            visible_text = await self.page.locator("body").inner_text(
                timeout=self._bounded_timeout_ms(self.read_timeout_ms)
            )
            output = {
                "url": self.page.url,
                "title": await self.page.title(),
                "text": visible_text[: self.max_text_chars],
            }
            self._record_event(
                "browser.page_read",
                {"domain": host, "characters_returned": min(len(visible_text), self.max_text_chars)},
            )

        self._record_event(
            "worker.resume_step_completed",
            {"index": instruction.step_index, "action": instruction.action,
             "purpose": instruction.purpose},
        )
        return BrowserActionResult(
            decision=fresh_decision,
            executed=True,
            output=output,
        )
