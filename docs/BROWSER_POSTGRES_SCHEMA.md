# PostgreSQL browser control-plane schema

The first PostgreSQL control-plane migration is available at
`migrations/0001_browser_control_plane.sql`. Marketplace registry and browser plans use migrations `0002` and `0003`; approval checkpoint binding is added by `0004`; one-time resume attempts/outbox by `0005`; attempt-aware queue jobs by `0006`; lease binding by `0007`; immutable resume cursors by `0008`; execution grants by `0009`; and paused resume attempts for renewed human approval by `0010`. Apply all required migrations in numeric order before using the corresponding PostgreSQL adapters.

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
from agentproof import (
    PostgresBrowserJobQueue,
    PostgresBrowserOutboxDispatcher,
    PostgresBrowserRunStore,
)

run_store = PostgresBrowserRunStore(database_url)
run = run_store.create_run(tenant_id, user_id, agent_slug, agent_version)
queue = PostgresBrowserJobQueue(database_url)  # creates the leased jobs table
dispatcher = PostgresBrowserOutboxDispatcher(database_url)

# Call only with tenant_id from the trusted authentication context.
count = dispatcher.dispatch_pending(tenant_id, limit=50)
```

For each tenant, it selects ready pending outbox rows with
`FOR UPDATE SKIP LOCKED`, inserts only tenant/run references into the leased
job table, and marks the outbox row delivered in the **same database
transaction**. A process crash rolls back both operations. The normal-run partial unique index on (tenant_id, run_id) makes initial dispatch idempotent. Resume jobs use a separate partial unique index on (tenant_id, attempt_id), allowing multiple separately fenced resume attempts for the same run without colliding with its original job.
Concurrent dispatchers do not claim the same row while its transaction is
open. The dispatcher does not lease rows separately or execute browser work.

The `PostgresBrowserRunStore` is now implemented. Its `create_run` operation
inserts the queued run, appends `run.created`, and inserts
`browser.run.requested` in one PostgreSQL transaction. The store applies the
tenant context on every operation and implements run listing, transitions,
event history, cancellation, and atomic action-budget consumption.

The Browser Run router now accepts an injected run-store/approval-store pair,
including the PostgreSQL implementations. For PostgreSQL, pass both explicitly:

```python
from agentproof import (
    PostgresBrowserApprovalStore,
    PostgresBrowserRunStore,
    create_browser_router,
)

runs = PostgresBrowserRunStore(database_url)
approvals = PostgresBrowserApprovalStore(runs)
router = create_browser_router(runs, sqlite_registry, identity_resolver, approvals)
```

The SQLite Marketplace registry remains the current registry implementation;
a PostgreSQL registry and full hosted application composition are still
pending. The PostgreSQL approval store uses the same tenant-scoped transaction
context, enforces requester/approver separation, and appends approval audit
events in the same transaction as the decision. The separate
`PostgresBrowserApprovalResumeStore` atomically consumes an approved record,
validates its durable checkpoint and request digest, transitions the run to
`queued`, records a unique resume attempt, and writes a dedicated tenant-scoped
resume-outbox row. The `PostgresBrowserOutboxDispatcher` now publishes this
resume outbox to attempt-aware queue jobs in the same transaction that marks
each row delivered. It carries only tenant/run/attempt references and never
executes browser work. The dedicated `TrustedBrowserResumeExecutor` is implemented as a library composition, but it is not yet wired into a hosted worker service or authenticated resume API. Approval requests now load the
latest worker checkpoint inside the tenant transaction and bind the exact plan,
manifest, and policy-revision digests; caller-supplied action/resource values
must match that checkpoint.

## Remaining integration

- PostgreSQL Marketplace registry and complete hosted application composition.
- Deployment-managed migrations and database-role/RLS provisioning.
- A supervised dispatcher loop and isolated browser workers.
- End-to-end recovery, cancellation, and approval-resume tests.

Do not enable distributed browser workers solely because the queue and
outbox-dispatch primitives exist.

## Validation

`tests/test_browser_migrations.py` applies the migration twice in an isolated
schema, creates the queue table, verifies that dispatch is idempotent, and
checks that one tenant's dispatch does not publish another tenant's outbox row.
CI runs this test when `AGENTPROOF_TEST_POSTGRES_DSN` is set.


## PostgreSQL Marketplace registry

Apply \`migrations/0002_marketplace_registry.sql\` after the browser control-plane migration. The PostgreSQL Marketplace adapter implements the same registry interface used by the Marketplace API and \`TrustedBrowserExecutor\`:

\`\`\`python
from agentproof import PostgresAgentRegistry, create_marketplace_router

registry = PostgresAgentRegistry(database_url)
router = create_marketplace_router(registry, trusted_identity_resolver)
\`\`\`

Published metadata and artifacts are globally discoverable to authenticated Marketplace users. Tenant installation-consent rows use forced RLS with the transaction-local \`agentproof.tenant_id\` context. Published versions are immutable through a database trigger; deployment grants must additionally deny UPDATE and DELETE to the application role. The API role needs SELECT/INSERT on versions, SELECT/INSERT/UPDATE on tenant consents, and must not own the tables or have \`BYPASSRLS\`.

The migration does not provision roles or grants: those are environment-specific deployment responsibilities. The application must use a least-privilege role and must not apply migrations with its runtime credentials.


## Immutable PostgreSQL browser plans

Apply \`migrations/0003_browser_plans.sql\` after \`0001_browser_control_plane.sql\`. \`PostgresBrowserPlanStore\` stores a bounded JSON plan (maximum 100 steps / 64 KiB), bound to a tenant, run, creator, and exact Marketplace manifest digest. Plans are immutable at the database layer and protected by forced tenant RLS.

The trusted executor reloads the plan and verifies that its manifest digest matches the exact published version before constructing a browser runtime. This prevents a plan created for one permission set from being replayed against another version. The plan store does not authorize destinations: the runtime must still enforce exact-domain permissions and policy on each navigation/read action.

Example:

\`\`\`python
from agentproof import PostgresBrowserPlanStore

plans = PostgresBrowserPlanStore(database_url)
plans.save_plan(
    tenant_id, run_id, steps,
    authenticated_user_id=authenticated_user_id,
    expected_manifest_digest=published.manifest_digest,
)
\`\`\`


Resume attempt finalization: `PostgresBrowserApprovalResumeStore.finish_attempt` performs a lease-fenced, tenant-scoped transaction across the resume job, attempt and run rows. It atomically writes terminal success/failure/cancellation or a non-terminal `paused` attempt state, then clears the attempt lease binding. A paused run remains `awaiting_approval`; its fresh checkpoint and pending approval are created atomically by `PostgresBrowserApprovalStore.pause_and_request`. The queue job must still be acknowledged separately with its original lease token.


## One-time browser egress capability consumption

Apply `migrations/0011_egress_capability_nonces.sql` after `0001_browser_control_plane.sql`. The migration creates a tenant-scoped, append-only nonce ledger. `PostgresEgressCapabilityStore.consume` verifies the HMAC capability and inserts its (tenant, run, nonce) tuple using a single `INSERT ... ON CONFLICT DO NOTHING RETURNING` statement. The primary key makes concurrent replay attempts race safely: at most one transaction can consume a given nonce.

The caller must wait for the transaction to commit before opening an outbound connection. A failed or rolled-back consume must never be treated as authorization. The ledger is only the durable replay-prevention primitive; it is not a proxy, DNS resolver, TLS connector, or host firewall. The future gateway must independently resolve the complete DNS answer set, reject special-use addresses, pin the verified address for the socket, preserve TLS hostname verification and SNI, and enforce network-level egress restrictions. Expired nonce rows require a separately controlled retention/maintenance policy; the immutable table deliberately does not permit application updates or deletes.
