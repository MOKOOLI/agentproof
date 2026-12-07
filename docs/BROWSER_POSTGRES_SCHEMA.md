# PostgreSQL browser control-plane schema

The first PostgreSQL control-plane migration is available at
`migrations/0001_browser_control_plane.sql`.

It creates tenant-scoped tables for:
- browser run lifecycle and bounded action budgets;
- append-only run events with per-run sequence numbers;
- approval decisions bound to request digests;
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

The `PostgresBrowserOutboxDispatcher` sets this context from its explicit
tenant argument using transaction-local `set_config`. That argument must be
resolved by trusted server authentication code, never copied from an untrusted
request body, URL parameter, queue message, or browser page. Use a dedicated
least-privilege application role; database superusers and roles with BYPASSRLS
are not constrained by RLS.

## Transactional outbox dispatcher

The dispatcher is implemented in `agentproof.browser_outbox`:

```python
from agentproof import PostgresBrowserJobQueue, PostgresBrowserOutboxDispatcher

queue = PostgresBrowserJobQueue(database_url)  # creates the leased jobs table
dispatcher = PostgresBrowserOutboxDispatcher(database_url)

# Call only with tenant_id from the trusted authentication context.
count = dispatcher.dispatch_pending(tenant_id, limit=50)
```

For each tenant, it selects ready pending outbox rows with
`FOR UPDATE SKIP LOCKED`, inserts only tenant/run references into the leased
job table, and marks the outbox row delivered in the **same database
transaction**. A process crash rolls back both operations. The unique
(tenant_id, run_id) constraint on the queue makes re-dispatch idempotent.
Concurrent dispatchers do not claim the same row while its transaction is
open. The dispatcher does not lease rows separately or execute browser work.

The run-creation API is **not yet** using this outbox transaction. Until a
PostgreSQL run store is implemented, the current Browser Run API and approval
store still use SQLite. The dispatcher is a usable primitive, not a complete
distributed execution deployment.

## Remaining integration

- PostgreSQL run and approval stores with tenant-context transaction wrappers.
- One transaction that creates the run, appends `run.created`, and inserts the
  outbox row.
- Authenticated API wiring and migrations managed by deployment tooling.
- A supervised dispatcher loop and isolated browser workers.
- End-to-end recovery, cancellation, and approval-resume tests.

Do not enable distributed browser workers solely because the queue and
outbox-dispatch primitives exist.

## Validation

`tests/test_browser_migrations.py` applies the migration twice in an isolated
schema, creates the queue table, verifies that dispatch is idempotent, and
checks that one tenant's dispatch does not publish another tenant's outbox row.
CI runs this test when `AGENTPROOF_TEST_POSTGRES_DSN` is set.
