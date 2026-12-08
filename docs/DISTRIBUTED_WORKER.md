# Lease-fenced distributed worker

**Status:** async lease-fenced queue consumer, trusted normal/resume executors, fail-closed router, and an injectable outbox-to-worker service are implemented. Deployment-specific store construction, identity/policy wiring, queue reaping, and hardened sandbox deployment remain outstanding.

## What it does

`LeasedBrowserWorker` claims one PostgreSQL browser job, starts a lease-heartbeat task, invokes an injected async executor, and acknowledges only after the executor completes while the lease remains valid.

```python
from agentproof import (\n    BrowserExecutorRouter,\n    IsolatedPlaywrightRuntimeFactory,\n    LeasedBrowserWorker,\n    PostgresBrowserJobQueue,\n    TrustedBrowserExecutor,\n    TrustedBrowserResumeExecutor,\n)

queue = PostgresBrowserJobQueue(DATABASE_URL)
worker = LeasedBrowserWorker(
    queue,
    worker_id="browser-worker-eu-1",
    lease_seconds=90,
)

# Build these dependencies from server-side configuration and secret-managed
# PostgreSQL credentials. The policy builder must bind tenant policy to the
# exact pinned manifest; never accept policy, plans, or credentials from a job.
run_executor = TrustedBrowserExecutor(
    run_store, registry, plan_store, isolated_runtime_factory,
)
resume_executor = TrustedBrowserResumeExecutor(
    run_store, registry, plan_store, approval_store, resume_store,
    isolated_runtime_factory, worker_id="browser-worker-eu-1",
)
executor = BrowserExecutorRouter(
    run_executor, resume_executor, worker_id="browser-worker-eu-1",
)

outcome = await worker.run_once(executor)

# For a supervised long-running process, stop_event is set by the
# application's signal/shutdown handler. An active job is allowed to finish.
stop_event = asyncio.Event()
processed_attempts = await worker.run_forever(
    execute_authorized_run,
    stop_event=stop_event,
    idle_sleep_seconds=1.0,
)
```

## Safety and delivery semantics

- Queue records contain only tenant/run references; the executor is responsible for retrieving authoritative run and plan data.
- The worker heartbeats at a bounded interval and cancels its executor coroutine if the lease is lost or the heartbeat authority errors; a database/network failure cannot be treated as proof of continued ownership.
- Acknowledgement and failure updates are fenced by job ID, worker ID, and lease token.
- Exceptions are non-retryable by default. A caller must explicitly supply a retry classifier, and may classify only failures known to precede externally visible effects.
- Error details are not copied into the queue; only the exception class is recorded to reduce accidental secret leakage.
- run_forever polls with bounded idle backoff and observes graceful shutdown between jobs; it does not abruptly interrupt an active browser operation.
- This is at-least-once job delivery, not exactly-once browser execution. A process can crash after a remote side effect and before acknowledgement. Such runs require reconciliation, not blind replay.
- Cancellation of the executor coroutine is cooperative. A production Playwright adapter must close its browser context/process on cancellation and enforce a hard process-level deadline.

## Trusted execution and job routing

`TrustedBrowserExecutor` handles only normal `run` jobs. It reloads the tenant-scoped run, resolves the exact immutable Marketplace version, verifies the canonical manifest digest and exact tenant installation consent, loads the server-controlled plan, and creates a per-run runtime context.

`TrustedBrowserResumeExecutor` handles only attempt-bound `resume` jobs. It validates the durable approval, checkpoint, one-time grant, active lease, immutable plan, and current manifest-bound policy before each instruction. A resumed execution uses a fresh browser context; it does not reuse cookies or browser state from a previous worker process.

`BrowserExecutorRouter` dispatches normal and resume jobs to their distinct executors and rejects unknown job kinds, malformed attempt IDs, and jobs not leased to the configured worker. This prevents a resume job from falling through to the normal executor and restarting a plan from step zero.

`IsolatedPlaywrightRuntimeFactory` launches a fresh Chromium process and non-persistent context per run. It is defense in depth, not a hostile-web sandbox: a hosted service still needs a hardened container/VM, OS-level network egress controls, CPU/memory/PID limits, process deadlines, and supervised cleanup. The runtime builder must construct `ManifestBoundAgentProof(tenant_policy, pinned_manifest)`; the executor verifies the exact tenant/run/manifest binding. Marketplace package code remains inert and is not executed.

The code primitives now exist, including PostgreSQL Marketplace registry and durable run/approval stores. What remains is a production composition root that constructs the stores, identity resolver, tenant policy builder, isolated runtime factory, executor router, outbox dispatcher, queue reaper, and worker lifecycle from deployment configuration.

## Browser sandbox deployment boundary

A non-root Chromium-capable image base and deployment security contract now live in `deploy/browser-sandbox/`. The image is not a complete sandbox and is not wired to the worker executor. It documents the required disposable one-job container/VM model, read-only filesystem, dropped capabilities, no-new-privileges, resource limits, hard process deadlines, and default-deny network egress through a separately enforced proxy/firewall. Docker bridge networking and Playwright request interception are explicitly not treated as egress isolation. A per-job launcher, enforced proxy/network policy, and deployment-level adversarial tests are still required.

## Not included yet

Hosted identity/tenant administration, production Marketplace UI, a per-job sandbox launcher with enforced OS/network isolation, remote event streaming, per-tenant concurrency/fairness controls, and a production-ready composition/deployment package remain outstanding.

Do not expose a worker endpoint publicly or deploy this platform as a complete browser service until those controls are implemented and tested.


## Mandatory manifest permission ceiling

A production runtime factory must construct \`ManifestBoundAgentProof(tenant_policy, pinned_manifest)\` and pass it as the \`PolicyGatedBrowserRuntime.engine\`. The trusted executor rejects a runtime that does not use this wrapper or whose manifest slug, version, or digest differs from the immutable registry version.

This creates an intersection, not a union: the manifest must grant the exact action and hostname, and the tenant policy must independently allow the action. Tenant policy can deny or require approval; it cannot expand the publisher-declared permission ceiling.


## Outbox-to-worker service

`BrowserWorkerService` now provides the application loop that dispatches transactional outbox rows for a server-supplied tenant set before asking the lease-fenced worker to claim one job. It accepts already-constructed dependencies rather than silently guessing production credentials or policy configuration.

```python
from agentproof import (
    BrowserExecutorRouter,
    BrowserWorkerService,
    LeasedBrowserWorker,
    PostgresBrowserJobQueue,
    PostgresBrowserOutboxDispatcher,
)

queue = PostgresBrowserJobQueue(DATABASE_URL)
dispatcher = PostgresBrowserOutboxDispatcher(DATABASE_URL)
worker = LeasedBrowserWorker(queue, worker_id="browser-worker-eu-1")
router = BrowserExecutorRouter(
    run_executor, resume_executor, worker_id="browser-worker-eu-1"
)
service = BrowserWorkerService(
    worker,
    router,
    dispatcher,
    # Resolve from trusted control-plane configuration, never request input.
    tenant_ids=load_enabled_tenant_ids,
)

stop_event = asyncio.Event()
processed = await service.run_forever(stop_event=stop_event)
```

The service first asks queues that expose `reap_expired()` to recover expired leases, validates the recovery count, dispatches each tenant in a bounded batch, and then consumes at most one queue job per cycle. Queue implementations without a reaper remain supported, but lease recovery must then be scheduled separately. It does not own tenant provisioning, database migrations, the policy builder, secret loading, queue lease reaping, or the OS-level browser sandbox. Those remain explicit deployment responsibilities. The older lower-level `LeasedBrowserWorker.run_forever(executor=...)` API remains available when an external scheduler already handles outbox dispatch.
