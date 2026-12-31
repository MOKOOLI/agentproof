"""Ephemeral per-run Playwright browser isolation for trusted execution.

Each invocation launches a fresh browser process and a fresh non-persistent
browser context. No user-data directory, cookies, or storage state is reused.
This is a defense-in-depth boundary, not a substitute for OS/container network
sandboxing in a hosted deployment.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, cast

from agentproof.browser_queue import BrowserJob
from agentproof.browser_runs import BrowserRun
from agentproof.browser_runtime import PageProtocol, PolicyGatedBrowserRuntime
from agentproof.manifest import AgentManifest


RuntimeBuilder = Callable[
    [BrowserJob, BrowserRun, AgentManifest, PageProtocol],
    PolicyGatedBrowserRuntime,
]


class IsolatedPlaywrightRuntimeFactory:
    """Create one ephemeral Chromium process/context for a single browser run.

    The injected runtime builder must construct the tenant policy and
    ManifestBoundAgentProof engine from the pinned manifest and trusted run.
    The trusted executor independently verifies that binding before execution.
    """

    def __init__(
        self,
        runtime_builder: RuntimeBuilder,
        *,
        launch_options: dict[str, Any] | None = None,
    ) -> None:
        if not callable(runtime_builder):
            raise ValueError("runtime_builder must be callable")
        options = dict(launch_options or {})
        # Keep process isolation and headless operation under AgentProof control.
        forbidden = {"headless", "user_data_dir", "userDataDir"}
        if forbidden.intersection(options):
            raise ValueError("launch_options cannot override isolation settings")
        self.runtime_builder = runtime_builder
        self.launch_options = options

    @asynccontextmanager
    async def __call__(
        self,
        job: BrowserJob,
        run: BrowserRun,
        manifest: AgentManifest,
    ) -> AsyncIterator[PolicyGatedBrowserRuntime]:
        """Yield a policy runtime backed by a fresh, non-persistent browser."""
        if job.tenant_id != run.tenant_id or job.run_id != run.run_id:
            raise PermissionError("browser job does not match the authoritative run")
        if run.status.value != "queued" or run.cancel_requested:
            raise ValueError("only an active queued run may create a browser context")

        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Isolated browser execution requires agentproof[browser]"
            ) from exc

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                headless=True,
                **self.launch_options,
            )
            context = None
            try:
                # A new context is created for every run. Do not load storage_state,
                # persistent profiles, extensions, or cross-run cookies.
                context = await browser.new_context(
                    accept_downloads=False,
                    service_workers="block",
                )
                page = await context.new_page()
                runtime = self.runtime_builder(job, run, manifest, cast(PageProtocol, page))
                if not isinstance(runtime, PolicyGatedBrowserRuntime):
                    raise TypeError("runtime_builder must return PolicyGatedBrowserRuntime")
                if cast(object, runtime.page) is not cast(object, page):
                    raise PermissionError("runtime builder returned a different browser page")
                if runtime.tenant_id != job.tenant_id or runtime.run_id != job.run_id:
                    raise PermissionError("runtime builder returned a mismatched run identity")
                yield runtime
            finally:
                try:
                    if context is not None:
                        await context.close()
                finally:
                    await browser.close()
