from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest

from agentproof.browser_queue import BrowserJob
from agentproof.browser_runs import BrowserRun, BrowserRunStatus
from agentproof.browser_worker import BrowserStep
from agentproof.manifest import AgentManifest
from agentproof.registry import PublishedAgent
from agentproof.trusted_browser_executor import TrustedBrowserExecutor


def manifest() -> AgentManifest:
    return AgentManifest.from_dict({
        "schema_version": 1, "slug": "read-only-helper", "name": "Read only helper",
        "version": "1.0.0", "description": "A test agent", "publisher_id": "publisher_a",
        "runtime": "python3.12", "entrypoint": "agent.main:run",
        "permissions": {"actions": ["browser.read", "browser.navigate"],
                        "domains": ["example.com"], "data_access": []},
    })


def job() -> BrowserJob:
    return BrowserJob(
        job_id="job-1", tenant_id="tenant-a", run_id="run-1", status="leased",
        attempts=1, max_attempts=3, available_at=datetime.now(UTC),
        lease_owner="worker-a", lease_token="lease", lease_expires_at=datetime.now(UTC),
        last_error=None,
    )


def run(status: BrowserRunStatus = BrowserRunStatus.QUEUED) -> BrowserRun:
    now = datetime.now(UTC).isoformat()
    return BrowserRun(
        run_id="run-1", tenant_id="tenant-a", created_by="user-a",
        agent_slug="read-only-helper", agent_version="1.0.0", status=status,
        created_at=now, updated_at=now, max_actions=10, max_duration_seconds=60,
        max_page_chars=1000, actions_used=0, cancel_requested=False, error=None,
    )


class FakeRuns:
    def __init__(self, current: BrowserRun) -> None:
        self.current = current
        self.events: list[tuple[str, dict[str, object]]] = []
        self.lookup_calls = 0

    def get_run(self, tenant_id: str, run_id: str):
        self.lookup_calls += 1
        assert tenant_id == self.current.tenant_id
        assert run_id == self.current.run_id
        return self.current

    def append_event(self, tenant_id: str, run_id: str, event_type: str, payload: dict[str, object]):
        self.events.append((event_type, payload))


class FakeRegistry:
    def __init__(self, *, consent: bool = True, digest: str | None = None) -> None:
        item = manifest()
        self.published = PublishedAgent(
            slug=item.slug, version=item.version, publisher_id=item.publisher_id,
            manifest_json=item.canonical_json(), manifest_digest=digest or item.content_digest(),
            artifact_digest="a" * 64, artifact_size=12, published_at=datetime.now(UTC).isoformat(),
        )
        self.consent = consent
        self.consent_calls = 0

    def get(self, slug: str, version: str):
        return self.published

    def has_installation_consent(self, tenant_id: str, slug: str, version: str, manifest_digest: str):
        self.consent_calls += 1
        return self.consent


class FakePlan:
    manifest_digest = manifest().content_digest()
    plan_digest = "a" * 64
    steps = (BrowserStep("navigate", "https://example.com"),)


class FakePlans:
    def load_plan(self, tenant_id: str, run_id: str):
        return FakePlan()


class DummyRuntime:
    tenant_id = "tenant-a"
    run_id = "run-1"


def test_executor_checks_exact_installation_consent_before_runtime_creation() -> None:
    runs = FakeRuns(run())
    registry = FakeRegistry(consent=False)
    created = False

    @asynccontextmanager
    async def factory(_job, _run, _manifest):
        nonlocal created
        created = True
        yield DummyRuntime()

    executor = TrustedBrowserExecutor(runs, registry, FakePlans(), factory)
    with pytest.raises(PermissionError, match="has not consented"):
        asyncio.run(executor(job()))
    assert not created
    assert registry.consent_calls == 1


def test_executor_rejects_manifest_digest_mismatch_before_runtime_creation() -> None:
    runs = FakeRuns(run())
    registry = FakeRegistry(digest="0" * 64)
    created = False

    @asynccontextmanager
    async def factory(_job, _run, _manifest):
        nonlocal created
        created = True
        yield DummyRuntime()

    executor = TrustedBrowserExecutor(runs, registry, FakePlans(), factory)
    with pytest.raises(PermissionError, match="digest mismatch"):
        asyncio.run(executor(job()))
    assert not created


def test_executor_skips_cancelled_run_without_creating_browser() -> None:
    runs = FakeRuns(run(BrowserRunStatus.CANCELLED))
    registry = FakeRegistry()
    created = False

    @asynccontextmanager
    async def factory(_job, _run, _manifest):
        nonlocal created
        created = True
        yield DummyRuntime()

    executor = TrustedBrowserExecutor(runs, registry, FakePlans(), factory)
    asyncio.run(executor(job()))
    assert not created
    assert runs.events[0][0] == "worker.skipped_cancelled"


def test_executor_rejects_plan_bound_to_different_manifest_before_runtime_creation() -> None:
    runs = FakeRuns(run())
    registry = FakeRegistry()
    created = False

    class MismatchedPlans:
        def load_plan(self, tenant_id: str, run_id: str):
            class Plan:
                manifest_digest = "f" * 64
                plan_digest = "a" * 64
                steps = (BrowserStep("navigate", "https://example.com"),)
            return Plan()

    @asynccontextmanager
    async def factory(_job, _run, _manifest):
        nonlocal created
        created = True
        yield DummyRuntime()

    executor = TrustedBrowserExecutor(runs, registry, MismatchedPlans(), factory)
    with pytest.raises(PermissionError, match="different manifest digest"):
        asyncio.run(executor(job()))
    assert not created


def test_executor_rejects_runtime_without_manifest_bound_policy() -> None:
    runs = FakeRuns(run())
    registry = FakeRegistry(consent=True)
    created = False

    class UnboundRuntime:
        tenant_id = "tenant-a"
        run_id = "run-1"
        engine = object()

    @asynccontextmanager
    async def factory(_job, _run, _manifest):
        nonlocal created
        created = True
        yield UnboundRuntime()

    executor = TrustedBrowserExecutor(runs, registry, FakePlans(), factory)
    with pytest.raises(PermissionError, match="manifest permission ceiling"):
        asyncio.run(executor(job()))
    assert created



def test_normal_executor_rejects_resume_job_before_loading_run_or_runtime() -> None:
    runs = FakeRuns(run())
    registry = FakeRegistry()
    created = False

    @asynccontextmanager
    async def factory(_job, _run, _manifest):
        nonlocal created
        created = True
        yield DummyRuntime()

    resume_job = BrowserJob(
        job_id="resume-job-1", tenant_id="tenant-a", run_id="run-1",
        status="leased", attempts=1, max_attempts=3,
        available_at=datetime.now(UTC), lease_owner="worker-a",
        lease_token="lease-resume", lease_expires_at=datetime.now(UTC),
        last_error=None, job_kind="resume", attempt_id="attempt-1",
    )
    executor = TrustedBrowserExecutor(runs, registry, FakePlans(), factory)

    with pytest.raises(ValueError, match="dedicated resume-aware executor"):
        asyncio.run(executor(resume_job))

    assert runs.lookup_calls == 0
    assert registry.consent_calls == 0
    assert not created


def test_executor_rejects_manifest_bound_policy_for_different_manifest() -> None:
    from agentproof.manifest_policy import ManifestBoundAgentProof
    from agentproof.policy import Policy, PolicyRule, RuleEffect

    runs = FakeRuns(run())
    registry = FakeRegistry(consent=True)
    pinned = manifest()
    altered = AgentManifest.from_dict({
        "schema_version": 1, "slug": "read-only-helper", "name": "Read only helper",
        "version": "1.0.0", "description": "A test agent", "publisher_id": "publisher_a",
        "runtime": "python3.12", "entrypoint": "agent.main:run",
        "permissions": {"actions": ["browser.read", "browser.navigate"],
                        "domains": ["other.example"], "data_access": []},
    })
    engine = ManifestBoundAgentProof(
        Policy(rules=(PolicyRule(
            id="allow", effect=RuleEffect.ALLOW, action="*", resource="*"
        ),)),
        altered,
    )

    class MismatchedRuntime:
        tenant_id = "tenant-a"
        run_id = "run-1"

        def __init__(self) -> None:
            self.engine = engine

    @asynccontextmanager
    async def factory(_job, _run, _manifest):
        yield MismatchedRuntime()

    executor = TrustedBrowserExecutor(runs, registry, FakePlans(), factory)
    with pytest.raises(PermissionError, match="not bound to the pinned agent manifest"):
        asyncio.run(executor(job()))

    assert engine.manifest_digest != pinned.content_digest()
