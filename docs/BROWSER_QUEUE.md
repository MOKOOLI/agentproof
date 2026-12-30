# Distributed browser job queue

**Status:** PostgreSQL leased-queue primitive, async lease-fenced consumer, trusted normal/resume executors, and fail-closed job router are implemented. Hosted service composition and hardened browser sandbox deployment remain incomplete.

## Why this exists

The local BrowserWorker runs inside one Python process. PostgresBrowserJobQueue adds a shared coordination point so multiple independent worker processes can claim jobs without intentionally receiving the same live lease.

The queue stores only:
- tenant ID
- browser run ID
- attempt count and retry budget
- availability and lease metadata
- bounded last-error classification/text

It does not store browser plans, credentials, cookies, page text, screenshots, or arbitrary job payloads.

## Quick start

Install the optional dependency:

```bash
pip install "agentproof[postgres]"
```

Create the queue with a TLS-protected PostgreSQL DSN from your secret manager:

```python
from agentproof import PostgresBrowserJobQueue

queue = PostgresBrowserJobQueue(
    dsn=DATABASE_URL,
    table_name="agentproof_browser_jobs",
)

job = queue.enqueue(
    tenant_id="tenant-123",
    run_id="run-456",
    max_attempts=4,
)

claimed = queue.claim("browser-worker-eu-1", lease_seconds=90)
if claimed is not None:
    # Resolve the tenant/run through the trusted control plane.
    # Do not execute queue-supplied code or trust a client-supplied tenant.
    if queue.heartbeat(
        claimed.job_id,
        "browser-worker-eu-1",
        claimed.lease_token,
        lease_seconds=90,
    ):
        # Execute only after loading the authoritative run and rechecking policy.
        queue.acknowledge(
            claimed.job_id,
            "browser-worker-eu-1",
            claimed.lease_token,
        )
```

The example shows the queue coordination API only. It does not create or execute a browser session. See [DISTRIBUTED_WORKER.md](DISTRIBUTED_WORKER.md) for the lease-fenced async consumer and its executor contract.

## Lease and retry contract

- Normal enqueue is idempotent for (tenant_id, run_id). Resume enqueue is separately idempotent for (tenant_id, attempt_id), so a run can have its original job plus multiple distinct, auditable resume attempts.
- Queue rows identify their kind (`run` or `resume`) and carry an optional immutable resume-attempt ID; they still contain no browser plan, credentials, cookies, or page contents.
- Apply `migrations/0006_attempt_aware_browser_jobs.sql` to an existing default queue table before deploying the updated queue adapter.
- claim uses a transaction and FOR UPDATE SKIP LOCKED; each claim increments attempts and issues a random lease token.
- heartbeat, acknowledge, and fail require the exact worker ID and lease token, and reject expired leases. This fences off a worker whose lease has been replaced.
- fail(retryable=True) returns the job to pending only while attempts remain; otherwise the job becomes dead.
- reap_expired() recovers expired leases, returning jobs with attempts remaining to pending and moving exhausted jobs to dead.
- Workers should heartbeat well before lease expiry and stop work immediately when heartbeat fails.
- A queue lease is not a browser-action authorization. The worker must re-check run ownership, cancellation, budgets, manifest consent, and current AgentProof policy immediately before every action.

## Operational requirements

Run a periodic reaper (or call reap_expired from a supervised scheduler). Monitor pending age, lease expirations, retry counts, and dead-letter volume. Use a least-privilege database role, TLS, connection pooling appropriate to worker concurrency, and bounded worker concurrency.

## PostgreSQL control-plane schema

A tenant-scoped schema foundation and transactional-outbox design are documented in [BROWSER_POSTGRES_SCHEMA.md](BROWSER_POSTGRES_SCHEMA.md). The transactional outbox dispatcher now handles both normal run requests and the dedicated approval-resume outbox. Resume rows become queue jobs keyed by `(tenant_id, attempt_id)` in the same transaction that marks the outbox row delivered. Migration `0007_browser_resume_lease_binding.sql` adds lease identity fields to durable resume attempts. `PostgresBrowserApprovalResumeStore.claim_for_lease` verifies the exact live queue job, worker ID, token, tenant, run, and attempt, then binds the attempt to that lease; a replacement lease is accepted only when the queue presents a different active fencing token, including early retry/release. This is fencing groundwork, not action authorization. The resume store also exposes `assert_active_lease` for point-in-time revalidation before action boundaries; it cannot make a database check atomic with an external browser side effect. The normal trusted executor explicitly rejects `job_kind=resume`; `BrowserExecutorRouter` sends `run` and `resume` jobs to distinct trusted executors and rejects malformed, unknown, or wrong-worker jobs.

## Current limitations and next integration steps

- Browser run state and approval evidence still use the SQLite single-host prototype. A multi-host deployment must move run state, approvals, and queue coordination to a shared PostgreSQL-backed persistence layer before enabling distributed execution.
- Queue insertion is not yet transactionally coupled to run creation. The hosted control plane needs a transactional outbox or a single PostgreSQL transaction to prevent a run being created without a corresponding queue job.
- The trusted normal and resume executors now load authoritative tenant-scoped plans, verify exact Marketplace consent, bind manifest permissions, re-authorize actions, and use injected per-run runtime contexts. The queue consumer can route both job kinds through `BrowserExecutorRouter`; however, there is not yet a production composition root that constructs all PostgreSQL stores, policy engines, runtime factories, and worker lifecycle from deployment configuration. See [DISTRIBUTED_WORKER.md](DISTRIBUTED_WORKER.md).\n- The queue does not yet include a scheduler, priority/fairness policy, per-tenant concurrency limits, worker capability routing, or hosted worker lifecycle.
- A lease cannot guarantee exactly-once external side effects. Browser workers must be idempotent where possible and must re-authorize every action; a worker crash after a website side effect but before acknowledgement requires reconciliation, not blind replay.
- This primitive does not provide browser container isolation, secure egress, remote event streaming, or a production service.

Do not deploy distributed browser execution based on this queue alone.
