# Lease-fenced distributed worker

**Status:** async queue-consumer primitive; not yet a production browser executor.

## What it does

`LeasedBrowserWorker` claims one PostgreSQL browser job, starts a lease-heartbeat task, invokes an injected async executor, and acknowledges only after the executor completes while the lease remains valid.

```python
from agentproof import LeasedBrowserWorker, PostgresBrowserJobQueue

queue = PostgresBrowserJobQueue(DATABASE_URL)
worker = LeasedBrowserWorker(
    queue,
    worker_id="browser-worker-eu-1",
    lease_seconds=90,
)

async def execute_authorized_run(job):
    # Resolve the run by (job.tenant_id, job.run_id) through the trusted
    # PostgreSQL control plane. Never accept a plan from queue payload.
    # Check status/cancellation, pinned installation consent and current policy.
    # Create an isolated browser context and re-authorize every action.
    ...

outcome = await worker.run_once(execute_authorized_run)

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
- The worker heartbeats at a bounded interval and cancels its executor coroutine if the lease is lost.
- Acknowledgement and failure updates are fenced by job ID, worker ID, and lease token.
- Exceptions are non-retryable by default. A caller must explicitly supply a retry classifier, and may classify only failures known to precede externally visible effects.
- Error details are not copied into the queue; only the exception class is recorded to reduce accidental secret leakage.
- run_forever polls with bounded idle backoff and observes graceful shutdown between jobs; it does not abruptly interrupt an active browser operation.
- This is at-least-once job delivery, not exactly-once browser execution. A process can crash after a remote side effect and before acknowledgement. Such runs require reconciliation, not blind replay.
- Cancellation of the executor coroutine is cooperative. A production Playwright adapter must close its browser context/process on cancellation and enforce a hard process-level deadline.

## Trusted execution composition boundary

`TrustedBrowserExecutor` is the next integration layer. It treats queue rows as references, reloads the tenant-scoped run, resolves the exact immutable Marketplace version, verifies the canonical manifest digest and exact tenant installation consent, and loads a server-controlled tenant-scoped browser plan before creating a runtime context.

The injected runtime-context factory is responsible for a fresh isolated browser context per invocation and for constructing policy from the pinned manifest permissions. The executor verifies that the returned runtime is bound to the same tenant and run. It never imports or executes Marketplace package code. The current Registry is SQLite-only, so this composition is a prototype boundary until the Marketplace registry is moved to PostgreSQL and the hosted composition layer supplies production adapters.

## Not included yet

This class does not load a browser plan, create browser contexts, check Marketplace installation consent, resolve approvals, update PostgreSQL run lifecycle state, stream events, or enforce tenant concurrency. Those responsibilities belong in the next trusted executor adapter and hosted composition layer.

Do not expose a worker endpoint publicly or deploy this primitive as a complete browser service.


## Mandatory manifest permission ceiling

A production runtime factory must construct \`ManifestBoundAgentProof(tenant_policy, pinned_manifest)\` and pass it as the \`PolicyGatedBrowserRuntime.engine\`. The trusted executor rejects a runtime that does not use this wrapper or whose manifest slug, version, or digest differs from the immutable registry version.

This creates an intersection, not a union: the manifest must grant the exact action and hostname, and the tenant policy must independently allow the action. Tenant policy can deny or require approval; it cannot expand the publisher-declared permission ceiling.
