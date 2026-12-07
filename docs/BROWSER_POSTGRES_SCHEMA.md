# PostgreSQL browser control-plane schema

The first PostgreSQL control-plane migration is available at
`migrations/0001_browser_control_plane.sql`.

It creates tenant-scoped tables for:
- browser run lifecycle and bounded action budgets;
- append-only run events with per-run sequence numbers;
- immutable approval decisions bound to request digests;
- a transactional outbox row linked to each requested browser run.

## Tenant isolation

The migration enables and forces row-level security on all four tables. Policies
compare `tenant_id` with the transaction-local PostgreSQL setting
`agentproof.tenant_id`.

Trusted server code must set that value on every transaction that accesses
these tables, for example:

```sql
BEGIN;
SET LOCAL agentproof.tenant_id = 'tenant-from-authentication';
-- tenant-scoped reads/writes
COMMIT;
```

Never derive this setting from an untrusted request body, URL parameter, queue
message, or browser page. Use a dedicated least-privilege application role;
database superusers and roles with BYPASSRLS are not constrained by RLS.

## Transactional outbox contract

The intended create-run transaction is:

1. Insert the queued run.
2. Append its `run.created` event.
3. Insert one `browser.run.requested` outbox row.
4. Commit all three writes together.

A dispatcher will lease pending outbox rows, enqueue only tenant/run references
into `agentproof_browser_jobs`, and mark the outbox row delivered in a single
database transaction. The unique (tenant_id, run_id) constraints make retries
idempotent.

**Important:** this migration is a schema foundation, not a completed runtime
integration. The current Browser Run API and approval store still use SQLite;
the PostgreSQL stores, tenant-context transaction wrapper, outbox dispatcher,
and API wiring are future implementation work. Do not enable distributed
browser workers solely because this migration exists.

## Validation

`tests/test_browser_migrations.py` applies the migration twice in an isolated
schema, verifies the run/outbox relationship, and confirms rollback removes
both records. CI runs this test when `AGENTPROOF_TEST_POSTGRES_DSN` is set.
