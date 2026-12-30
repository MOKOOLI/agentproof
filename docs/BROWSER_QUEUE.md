# Distributed browser job queue

**Status:** PostgreSQL leased queue, transactional outbox dispatcher, lease-fenced
worker consumer, and trusted normal/resume executors are implemented. The
production worker process, runtime factory, and hardened browser sandbox
deployment remain incomplete.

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

## Platform composition and credentials

create_oidc_platform supports separate connection strings:
- dsn for API-side browser run, plan, approval, and resume stores;
- worker_dsn for worker-side copies of those stores, the queue, and the
  transactional outbox dispatcher;
- membership_dsn for OIDC membership lookup;
- marketplace_api_dsn for publisher/API registry writes;
- marketplace_worker_dsn for read-only worker registry access.

worker_dsn must point to the same PostgreSQL database/schema as dsn, but use a
separate database role. When omitted, the factory reuses the API-side stores
for backward compatibility. The worker registry defaults to worker_dsn when
provided, otherwise to the Marketplace API registry DSN. See
MARKETPLACE_DATABASE_ROLES.md for grant boundaries and remaining gaps.

The factory builds both API and worker components in one Python process. A
deployment must still run and supervise worker_service separately from the
public API process, provide a trusted runtime context factory, apply
migrations, and enforce OS/network isolation. Separate DSNs do not by
themselves prove that production grants are correct.

## Current limitations

- Per-job disposable browser container/VM launching and enforced default-deny
  egress are not yet implemented.
- Runtime context factory, process supervision, forced cleanup, and
  cancellation-to-browser/tunnel propagation need deployment evidence.
- API rate limits, idempotency controls, per-tenant concurrency enforcement,
  event retention, artifact storage, metering, and a finished user dashboard
  remain incomplete.
- A lease cannot guarantee exactly-once external side effects. A crash after a
  website side effect but before acknowledgement requires reconciliation, not
  blind replay.

Do not deploy distributed browser execution based on the queue primitive or
image build alone.
