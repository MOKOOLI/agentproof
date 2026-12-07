from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import ModuleType

import pytest

from agentproof.browser_queue import BrowserJob
from agentproof.browser_runs import BrowserRun, BrowserRunStatus
from agentproof.engine import AgentProof
from agentproof.isolated_playwright import IsolatedPlaywrightRuntimeFactory
from agentproof.manifest import AgentManifest
from agentproof.models import Principal
from agentproof.policy import Policy
from agentproof.browser_runtime import PolicyGatedBrowserRuntime


def make_run() -> BrowserRun:
    now = datetime.now(UTC).isoformat()
    return BrowserRun(
        run_id="run-1", tenant_id="tenant-a", created_by="user-a",
        agent_slug="research", agent_version="1.0.0",
        status=BrowserRunStatus.QUEUED, created_at=now, updated_at=now,
        max_actions=5, max_duration_seconds=60, max_page_chars=1000,
        actions_used=0, cancel_requested=False, error=None,
    )


def make_job() -> BrowserJob:
    return BrowserJob(
        job_id="job-1", tenant_id="tenant-a", run_id="run-1", status="leased",
        attempts=1, max_attempts=3, available_at=datetime.now(UTC),
        lease_owner="worker-a", lease_token="token",
        lease_expires_at=datetime.now(UTC), last_error=None,
    )


def make_manifest() -> AgentManifest:
    return AgentManifest.from_dict({
        "schema_version": 1, "slug": "research", "name": "Research",
        "version": "1.0.0", "description": "Read only research", "publisher_id": "pub",
        "runtime": "python3.12", "entrypoint": "agent.main:run",
        "permissions": {"actions": ["browser.navigate"], "domains": ["example.com"],
                        "data_access": []},
    })


class FakePage:
    url = "about:blank"

    async def route(self, pattern, handler):
        self.route_handler = handler

    async def goto(self, url, *, wait_until, timeout):
        self.url = url

    async def title(self):
        return "Example"

    def locator(self, selector):
        raise AssertionError("page read not expected")


class FakeContext:
    def __init__(self):
        self.page = FakePage()
        self.closed = False

    async def new_page(self):
        return self.page

    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self):
        self.contexts = []
        self.closed = False

    async def new_context(self, **kwargs):
        assert kwargs == {"accept_downloads": False, "service_workers": "block"}
        context = FakeContext()
        self.contexts.append(context)
        return context

    async def close(self):
        self.closed = True


class FakeChromium:
    def __init__(self):
        self.browsers = []
        self.launches = []

    async def launch(self, **kwargs):
        self.launches.append(kwargs)
        browser = FakeBrowser()
        self.browsers.append(browser)
        return browser


class FakePlaywright:
    def __init__(self):
        self.chromium = FakeChromium()


class FakePlaywrightManager:
    def __init__(self, playwright):
        self.playwright = playwright
        self.exited = False

    async def __aenter__(self):
        return self.playwright

    async def __aexit__(self, exc_type, exc, tb):
        self.exited = True


class FakeRunStore:
    def __init__(self, run):
        self.run = run

    def get_run(self, tenant_id, run_id):
        assert (tenant_id, run_id) == (self.run.tenant_id, self.run.run_id)
        return self.run

    def append_event(self, *args, **kwargs):
        return None

    def consume_action_budget(self, *args, **kwargs):
        return None


def install_fake_playwright(monkeypatch):
    playwright = FakePlaywright()
    managers = []

    def factory():
        manager = FakePlaywrightManager(playwright)
        managers.append(manager)
        return manager

    package = ModuleType("playwright")
    api = ModuleType("playwright.async_api")
    api.async_playwright = factory
    package.async_api = api
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)
    return playwright, managers


def test_factory_uses_fresh_ephemeral_browser_context_per_run(monkeypatch):
    playwright, managers = install_fake_playwright(monkeypatch)
    run = make_run()
    job = make_job()
    store = FakeRunStore(run)
    pages = []

    def build_runtime(_job, _run, _manifest, page):
        pages.append(page)
        return PolicyGatedBrowserRuntime(
            page, AgentProof(Policy(rules=())), agent_id="research",
            principal=Principal("user-a"), allowed_domains=("example.com",),
            run_store=store, tenant_id="tenant-a", run_id="run-1",
        )

    factory = IsolatedPlaywrightRuntimeFactory(build_runtime)

    async def exercise():
        for _ in range(2):
            async with factory(job, run, make_manifest()) as runtime:
                assert runtime.page is pages[-1]
                assert runtime.tenant_id == "tenant-a"

    asyncio.run(exercise())

    assert len(playwright.chromium.browsers) == 2
    assert len(pages) == 2 and pages[0] is not pages[1]
    assert all(browser.closed for browser in playwright.chromium.browsers)
    assert all(context.closed for browser in playwright.chromium.browsers
               for context in browser.contexts)
    assert all(manager.exited for manager in managers)
    assert all(launch == {"headless": True} for launch in playwright.chromium.launches)


def test_factory_rejects_job_run_identity_mismatch_before_launch(monkeypatch):
    playwright, _ = install_fake_playwright(monkeypatch)
    run = make_run()
    wrong_job = BrowserJob(
        job_id="job-2", tenant_id="tenant-other", run_id="run-1", status="leased",
        attempts=1, max_attempts=3, available_at=datetime.now(UTC),
        lease_owner="worker-a", lease_token="token",
        lease_expires_at=datetime.now(UTC), last_error=None,
    )
    factory = IsolatedPlaywrightRuntimeFactory(
        lambda *_args: pytest.fail("runtime builder must not be called")
    )

    async def exercise():
        with pytest.raises(PermissionError, match="does not match"):
            async with factory(wrong_job, run, make_manifest()):
                pass

    asyncio.run(exercise())
    assert playwright.chromium.browsers == []


def test_factory_does_not_allow_persistent_profile_overrides():
    with pytest.raises(ValueError, match="cannot override"):
        IsolatedPlaywrightRuntimeFactory(lambda *_args: None, launch_options={"user_data_dir": "/tmp/profile"})
