# Browser Run Control API (v1 prototype)

**Status:** authenticated run-control router and application-level worker composition root are implemented. A production deployment, process supervisor, and operational worker service are not yet configured.

## Router setup

Mount `create_browser_router(run_store, registry, identity_resolver)` on a FastAPI application. For durable resume scheduling, also inject the PostgreSQL `resume_store` as the optional keyword argument; without it, the resume endpoint returns `503`. The identity resolver must verify the session/token and derive `user_id` and `tenant_id` from trusted authentication state. The router has no anonymous/default identity mode.

## Routes

### Create a run

`POST /v1/browser/runs`

Request:
```json
{
  "agent_slug": "web-research",
  "agent_version": "1.0.0",
  "max_actions": 50,
  "max_duration_seconds": 600,
  "max_page_chars": 12000
}
```

- The router derives tenant and user IDs from the verified identity. Extra fields such as `tenant_id` or `created_by` are rejected.
- The requested immutable Marketplace version must exist.
- The authenticated tenant must have explicit installation consent for the exact manifest digest.
- The run is created in `queued` state with validated action, duration, and page-text budgets.
- The endpoint does not execute the agent or launch a browser.

### List run history

`GET /v1/browser/runs?limit=50`

Returns a keyset-paginated run history. By default, authenticated users see only runs they created. Principals with the trusted `tenant_admin` or `admin` role can see all runs in their authenticated tenant. Pagination uses the pair `before_created_at` and `before_run_id` from `next_cursor`; both must be supplied together.

### Read run state

`GET /v1/browser/runs/{run_id}`

Returns the run only if it belongs to the authenticated tenant. Other tenants receive the same `404` as a nonexistent run.

### Read ordered events

`GET /v1/browser/runs/{run_id}/events?after_sequence=0&limit=100`

Returns tenant-scoped, monotonically sequenced events. Event payloads are JSON objects and should contain redacted operational metadata only.

### Live event stream (Server-Sent Events)

`GET /v1/browser/runs/{run_id}/events/stream?after_sequence=0`

Streams the persisted event ledger as `text/event-stream`. Each event carries its monotonically increasing sequence in the SSE `id` field and its event type in `event`; clients may reconnect with `Last-Event-ID` to replay only later events. The stream checks the authenticated tenant before opening, polls the durable store for newly appended events, emits periodic keep-alives, and closes after a terminal run status has been fully delivered. This is a single-process polling stream over the configured run store, not a managed pub/sub service; production still needs bounded connection management, retention, proxy buffering configuration, and load testing.

### Request cancellation

`POST /v1/browser/runs/{run_id}/cancel`

Queued runs are marked cancelled immediately. Running or approval-paused runs receive a durable cancellation flag; the worker must observe it and transition the run to `cancelled`.


### Durable human approval evidence

`POST /v1/browser/runs/{run_id}/approvals`

Creates (or returns the existing idempotent record for) an approval request while the run is `awaiting_approval`. The run creator supplies exactly `step_index`, `action`, and `resource`; the store compares them with the latest durable worker checkpoint rather than trusting client-supplied values. The checkpoint must contain valid plan, manifest, and policy-revision SHA-256 digests. The approval digest binds all of these fields, and the approval record stores the three immutable digests.

`GET /v1/browser/runs/{run_id}/approvals`

Lists approval records scoped to the authenticated tenant and run.

`POST /v1/browser/approvals/{approval_id}/decision`

Only principals with the trusted `tenant_admin` or `admin` role may decide. The request must include `decision` (`approved` or `denied`) and the exact `request_digest`; `reason` is optional. The requester cannot approve their own action. A decision is immutable and appended to the run's ordered audit events. Existing legacy approval records without the three checkpoint bindings remain readable but are not eligible for any future resume operation.

`POST /v1/browser/approvals/{approval_id}/resume`

Only trusted tenant administrators may request resumption. The request body contains exactly the immutable `request_digest`. The injected durable resume store atomically consumes the approved checkpoint, returns an attempt-bound resume record, and writes the resume outbox entry; the endpoint returns `202`. Repeated requests are handled by the store's one-time/idempotent consumption rules. This schedules work only: it does not execute browser actions inside the API request. A hosted dispatcher and dedicated worker must be configured separately.

**Important:** approval is durable evidence, not an execution bypass. An approved record does not resume a worker, change the policy engine's decision, or execute the requested action. A future worker-resume protocol must re-check the exact action/resource digest, cancellation state, run budgets, current policy, and approval expiry before execution. No side-effecting browser action is enabled by this prototype.

## Security and deployment limits

- All identity values are server-derived; the API does not accept a tenant ID in any route or body.
- Run creation requires tenant consent pinned to the exact Marketplace manifest digest.
- Cross-tenant reads, event listing, and cancellation are denied.
- The current run store is SQLite and suitable only for local/single-host prototypes.
- The API request process does not itself execute browser jobs. `create_platform(...)` provides application-level wiring for the PostgreSQL stores, outbox dispatcher, lease-fenced worker, and separate normal/resume executors. Deployment still must start and supervise `worker_service`, provision the runtime factory and verified identity resolver, apply migrations, and enforce OS/network sandbox controls.
- Production requires PostgreSQL, a durable queue, worker authentication, per-tenant quotas, cancellation propagation, artifact retention, live event streaming, and security integration tests.
