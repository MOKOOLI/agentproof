# Distributed browser job queue

**Status:** PostgreSQL leased queue, transactional outbox dispatcher, lease-fenced
worker consumer, and trusted normal/resume executors are implemented. The
dispatcher waits for an immutable plan before releasing a normal run job.
API-only and worker-only composition factories plus a signal-aware worker
entry point are available; a production runtime factory and hardened browser
sandbox deployment remain incomplete.

## Queue boundary

The queue stores only:
- tenant ID and browser run ID;
- job kind and immutable resume-attempt ID;
- attempt count and retry budget;
- availability and lease metadata;
- bounded last-error classification/text.

It does not store browser plans, credentials, cookies, page text, screenshots,
or arbitrary job payloads. The shared queue table is intentionally not
tenant-RLS scoped because trusted worker pools claim jobs across tenants. Keep
the worker credential private and never expose queue operations through a
tenant-facing API.

## Schema lifecycle

The queue table and indexes are migration-managed:
- migration 0001 creates the base queue table and claim/lease indexes;
- migration 0006 adds run/resume job identity and partial unique indexes;
- later migrations add lease-fenced resume state.

Apply all required migrations in numeric order before starting the queue
adapter. The PostgresBrowserJobQueue constructor only verifies that the
configured table exists; it does not issue CREATE, ALTER, or index DDL.
Application credentials therefore do not need schema-owner privileges.

For a local integration test that uses a custom table name, create that table
and its indexes in the test fixture before constructing the adapter.

## Lease and retry contract

- Normal enqueue is idempotent for (tenant_id, run_id). Resume enqueue is
  separately idempotent for (tenant_id, attempt_id).
- Queue rows identify their kind (run or resume) and carry an optional
  immutable resume-attempt ID.
- claim uses FOR UPDATE SKIP LOCKED; each claim increments attempts and issues
  a random lease token.
- heartbeat, acknowledge, and fail require the exact worker ID and lease token
  and reject expired leases.
- fail(retryable=True) returns the job to pending only while attempts remain;
  otherwise the job becomes dead.
- reap_expired recovers expired leases in bounded batches.
- Workers should heartbeat well before lease expiry and stop work immediately
  when heartbeat fails.
- A queue lease is not browser-action authorization. The worker must reload
  authoritative run, consent, plan, and policy state before every action.

## Run and plan atomicity

When the hosted Browser API is configured with a PostgreSQL plan store,
POST /v1/browser/runs requires a declarative plan. The API writes the run,
immutable manifest-bound plan, audit events, and outbox notification in one
transaction. Invalid plans roll back all of those records.

The dispatcher independently checks for a matching immutable plan before
releasing a normal run outbox row to the queue. If a legacy/internal caller
creates a run first and saves its plan later, the outbox row stays pending
until the plan exists. A worker therefore cannot claim a run that has no plan.
Resume outbox rows refer to an already-existing plan and immutable attempt.

## Separate process composition

For an API process, use create_oidc_api_platform. It constructs only the
authenticated FastAPI app and API-side stores; it does not create a worker
queue, dispatcher, or browser executor.

For a worker process, use create_worker_platform. It constructs only worker
stores, the queue, dispatcher, and trusted normal/resume executors. It does not
create a public FastAPI app or an OIDC membership store. Its DSN must point to
the same PostgreSQL database/schema as the API DSN but authenticate as the
worker role.

The agentproof-worker console entry point loads a deployment-owned factory
from AGENTPROOF_WORKER_FACTORY=module:callable, then handles SIGINT/SIGTERM
through the worker service stop event. The factory module supplies the
runtime context factory and trusted tenant enumerator. Never let a request,
Marketplace package, manifest, or browser page select this import path.

The combined create_oidc_platform/create_platform factories remain available
for backward-compatible in-process deployments and tests. They construct
both sides in one process and are not a process-isolation boundary.

See WORKER_DEPLOYMENT.md, BROWSER_API.md, and MARKETPLACE_DATABASE_ROLES.md
for process, API, and credential boundaries.

## Current limitations

- Per-job disposable browser container/VM launching and enforced default-deny
  egress are not yet implemented.
- The core package does not supply a production runtime context factory,
  process-level browser cleanup, or a deployment supervisor configuration.
- A natural-language planner, write/side-effect browser actions, API rate
  limits, idempotency controls, per-tenant concurrency enforcement, event
  retention, artifact storage, metering, and a finished user dashboard remain
  incomplete.
- A lease cannot guarantee exactly-once external side effects. A crash after a
  website side effect but before acknowledgement requires reconciliation, not
  blind replay.

Do not deploy distributed browser execution based on the queue primitive or
image build alone.
