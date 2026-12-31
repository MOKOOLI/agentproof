# PostgreSQL browser control-plane schema

Apply migrations in numeric order before starting any PostgreSQL adapter.
Migration 0001 creates tenant-scoped run, event, approval, and outbox tables,
plus the shared worker queue table. Later migrations add Marketplace registry
(0002), immutable browser plans (0003), approval checkpoint binding (0004),
resume attempts/outbox (0005), attempt-aware queue jobs (0006), resume lease
binding (0007), immutable resume cursors (0008), one-time execution grants
(0009), paused resume attempts (0010), egress capability nonces (0011),
workflow checkpoints (0012), trusted OIDC memberships (0013), the tenant/user-scoped browser idempotency ledger (0014), tenant-scoped API rate-limit counters (0015), and the global browser-execution kill switch with immutable operations audit events (0016).

## Tenant-scoped state

The migrations enable and force row-level security on tenant-owned tables.
Policies compare tenant_id with the transaction-local PostgreSQL setting
agentproof.tenant_id. Trusted server code sets this value on every tenant
transaction. Do not use session-wide settings with pooled connections.

The browser queue table is intentionally not tenant-RLS scoped: it is a
shared internal coordination table used by trusted worker pools to claim jobs
across tenants. It contains only tenant/run references and lease metadata.
Keep it inaccessible to API users and grant access only to the worker role.

## Migration-managed queue

Migration 0001 creates the base agentproof_browser_jobs table. Migration 0006
adds job_kind and attempt_id plus the partial unique indexes for run and
resume jobs. PostgresBrowserJobQueue verifies that its table exists and never
creates or alters schema objects at runtime. Runtime database roles therefore
do not require CREATE, ALTER, or schema ownership privileges.

## Transactional outbox and plan gating

PostgresBrowserRunStore.create_run inserts a queued run, appends run.created,
and inserts browser.run.requested in one transaction. For hosted API task
creation, create_run_with_plan inserts the run, immutable plan, run.created
and run.plan_saved events, and the outbox row in one tenant-scoped transaction.
Any plan or outbox failure rolls back the complete operation.

The dispatcher independently selects only normal outbox rows whose matching
immutable plan exists. A legacy caller may create a run and save the plan
later; the outbox row remains pending until the plan exists. This closes the
race where a worker could claim a queued run before its plan had been stored.

Browser run creation optionally accepts an Idempotency-Key. The API hashes the
client key and canonical validated request, scopes the ledger by authenticated
tenant and user, and commits the ledger row with the run, plan, audit events,
and outbox in one transaction. PostgreSQL requests for the same scope/key
serialize with a transaction-scoped advisory lock. Replays re-run authentication,
tenant consent, and request validation; matching requests return the original
run/plan with HTTP 200, while a changed request returns HTTP 409. The 30-day
expires_at value is a retention marker only: expired keys are not reused and
no cleanup process is enabled. The API role requires SELECT and INSERT on
agentproof_browser_idempotency (see MARKETPLACE_DATABASE_ROLES.md).

The approval-resume store writes a dedicated tenant-scoped resume outbox row
when it consumes an approved checkpoint. PostgresBrowserOutboxDispatcher
selects ready rows with FOR UPDATE SKIP LOCKED, inserts only tenant/run/attempt
references into the shared queue, and marks the outbox row delivered in the
same transaction. A process crash rolls back both sides.

The dispatcher sets transaction-local tenant context from its explicit
tenant argument. That tenant must come from trusted server configuration,
never from a request body, URL, queue message, or browser page.

## Registry and plans

PostgresAgentRegistry implements the Marketplace registry interface. It
stores immutable version metadata and package bytes, verifies artifact
digests on download, and uses forced RLS for tenant installation consent.
Published versions are protected by an immutability trigger and deployment
grants must deny UPDATE and DELETE. See MARKETPLACE_DATABASE_ROLES.md.

PostgresBrowserPlanStore stores bounded immutable plans bound to tenant, run,
creator, and exact Marketplace manifest digest. The hosted Browser API accepts
only navigate/read_page plan steps, validates HTTPS and manifest domain
ceilings, and atomically stores the plan before outbox dispatch. Trusted
executors reload the plan and exact published version before constructing a
browser runtime. Plans do not independently authorize destinations; the
runtime must enforce manifest permission ceilings and current policy on every
action.

## API and worker process composition

create_oidc_api_platform builds only the authenticated Browser/Marketplace API
and API-side stores. create_worker_platform builds only the worker-side stores,
queue, dispatcher, and trusted normal/resume executors. The agentproof-worker
entry point loads a deployment-owned factory and handles SIGINT/SIGTERM.

The older create_oidc_platform factory still wires both sides together for
backward-compatible in-process use and tests. Production deployments should
use the API-only and worker-only factories so each process receives only its
own database credentials.

Production role grants, migration ownership, deployment supervision, runtime
context construction, browser isolation, and egress firewall enforcement
remain deployment responsibilities. Keep public browser execution disabled
until the NO-GO gates in PRODUCTION_READINESS.md have deployment evidence.

## Validation

tests/test_browser_migrations.py applies the ordered migrations twice in an
isolated schema, verifies the queue table is created by migration rather than
the runtime adapter, and exercises plan-gated transactional outbox dispatch.
PostgreSQL integration tests also verify API run/plan atomicity and
Marketplace consent RLS with a restricted non-owner role. CI runs these tests
against PostgreSQL 17.
