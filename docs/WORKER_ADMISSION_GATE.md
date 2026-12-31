# Worker admission control

The hosted worker platform uses a durable PostgreSQL control row shared by all worker processes.

- The worker service refreshes the control state before queue maintenance, dispatch, and each new job claim.
- A missing row, invalid state, or database read failure closes admission. The process retries on its next polling cycle rather than permanently disabling itself.
- The PostgreSQL queue enforces the control row inside the same transaction as a claim. It takes a shared row lock, so a committed pause transition serializes with new claims.
- Active jobs are fenced by the control epoch. Lease heartbeats and final acknowledgements verify that the worker's claimed epoch is still current; stale workers cannot report success or schedule retries after a pause/epoch bump. A fenced failure is terminal.
- Browser executor cancellation remains cooperative. The executor must close its browser context in its cancellation/finally path. If a coroutine ignores cancellation beyond the bounded grace period, the worker raises a fatal cancellation-timeout error and must be terminated by its OS/container supervisor; it must not continue claiming jobs.

## Operational requirements

Apply migration `0016_worker_control_state.sql` before starting workers. Grant the worker role SELECT on `agentproof_worker_control`; grant only the separately authorized control-plane role the mutation permissions it needs. The migration intentionally does not grant runtime privileges.

This mechanism fences new claims after the durable pause is committed, active jobs at their next heartbeat, and final success/retry decisions at their next queue transaction. It does not guarantee exactly-once external side effects, undo a side effect that already occurred, or replace OS-level browser sandboxing and network egress isolation. Active-job propagation is bounded by the worker heartbeat interval; configure it below the maximum acceptable incident-response latency.


## Expired lease recovery and side-effect safety

Hosted worker factories set `requeue_expired_leases=False`. An expired browser job is dead-lettered instead of automatically replayed because a worker may have completed an external side effect immediately before crashing or losing database connectivity. Operators must inspect the run/evidence and explicitly create a new authorized attempt after determining whether replay is safe. Generic queue users may opt into requeueing only when their workload is idempotent or has an independently enforced idempotency key.

When an active worker detects a lost lease or a changed control epoch, it cancels the executor and best-effort marks the job non-retryable. If the database is unavailable, the production reaper's no-blind-retry policy remains the final protection.

## Restricted platform-control HTTP surface

`create_worker_control_router` exposes a minimal GET/POST API for operators,
but it is deliberately not mounted by the public `create_api_platform` or
`create_platform` factories. Deploy it only in a separate private management
service after authenticating administrators through a trusted resolver that
returns the server-derived `platform_admin` role and tenant membership.

The router requires the shared PostgreSQL rate limiter's `worker.control`
bucket (10 requests per 60 seconds by default), fails closed if rate limiting
or the control store is unavailable, rejects oversized/ambiguous JSON bodies,
and derives the audit actor from the authenticated identity. The POST body
contains only `enabled` and a mandatory human-readable `reason`; callers cannot
supply or override the actor ID.

The management service must use a dedicated control-store credential with the
minimum mutation privileges required by migration 0016. Never reuse the
public API or worker credential for this router. Network privacy, TLS,
administrator provisioning, credential rotation, and deployment isolation
remain responsibilities of the operator; the code does not provision them.


### Platform-admin isolation hardening

The management router requires an explicit platform_tenant_id from trusted
deployment configuration. A caller must have the server-resolved
platform_admin role and belong to that exact platform tenant; a tenant
administrator with a similarly named role in an ordinary tenant is rejected.
The router accepts only PostgresBrowserRateLimiter, not the local SQLite
limiter or an arbitrary duck-typed implementation, so its rate limit is shared
across management-service processes. Apply migrations 0015 and 0016 before
mounting it. Keep the control-store and limiter credentials least-privileged
and isolated from the public API and worker roles.


### Required management-service wiring

A deployment-owned management application should construct the router with
three trusted inputs: the PostgreSQL worker-control store, the existing OIDC
identity resolver, and a PostgreSQL-backed rate limiter. Pass a reserved
platform tenant identifier from deployment configuration as
`platform_tenant_id`. The resolver must validate the identity token and
resolve membership/roles server-side; it must never accept role claims from
unverified headers or request JSON. The platform tenant must be provisioned
through a separate trusted administrative workflow.

The router deliberately refuses SQLite and custom in-memory limiters. Its
rate-limit connection needs access to migration 0015 under the same tenant RLS
contract, and its control-store connection needs the minimal privileges for
migration 0016. A separate management service should expose only this router
behind private network controls and TLS. This code does not create or deploy
that service, provision a platform administrator, or establish a firewall.


### Example least-privilege PostgreSQL grants

Apply role grants as the migration owner after migrations 0015 and 0016.
Replace the example role names and schema with deployment-owned values.
All three roles must be non-owner, NOSUPERUSER, and NOBYPASSRLS. The worker
role is read-only on the control row; only the dedicated management role can
change it. The limiter role is separate and receives only the operations
required by the tenant-scoped rate limiter.

```sql
ALTER ROLE agentproof_worker NOSUPERUSER NOBYPASSRLS;
ALTER ROLE agentproof_platform_control NOSUPERUSER NOBYPASSRLS;
ALTER ROLE agentproof_platform_limiter NOSUPERUSER NOBYPASSRLS;

GRANT USAGE ON SCHEMA public
    TO agentproof_worker, agentproof_platform_control, agentproof_platform_limiter;

GRANT SELECT ON TABLE public.agentproof_worker_control
    TO agentproof_worker;
GRANT SELECT ON TABLE public.agentproof_worker_control
    TO agentproof_platform_control;
GRANT UPDATE (enabled, epoch, reason, updated_by, updated_at)
    ON TABLE public.agentproof_worker_control
    TO agentproof_platform_control;

GRANT INSERT (control_id, epoch, enabled, reason, actor_id)
    ON TABLE public.agentproof_worker_control_events
    TO agentproof_platform_control;
GRANT USAGE, SELECT ON SEQUENCE
    public.agentproof_worker_control_events_event_id_seq
    TO agentproof_platform_control;

GRANT SELECT, INSERT, UPDATE, DELETE
    ON TABLE public.agentproof_api_rate_limits
    TO agentproof_platform_limiter;
```

Do not grant table ownership, schema CREATE, migration privileges, BYPASSRLS,
or superuser access to any runtime role. Verify grants against the actual
database owner and PostgreSQL version before production use; this illustrative
SQL does not provision roles or alter a live database.


## Durable pause semantics and limits

The worker service reads the durable control row before queue maintenance,
between tenant dispatches, and immediately before a new claim. The PostgreSQL
queue independently enforces the same control row under a shared row lock
inside claim, heartbeat, acknowledgement, and failure transactions. Each
claim captures the current control epoch in worker-process memory. A committed
pause or pause/resume transition invalidates that lease at its next heartbeat
or final queue operation; the worker then cancels the executor and cannot
acknowledge success or schedule a retry from the stale epoch.

This is not an instantaneous process kill. Active-job cancellation latency is
bounded by the configured heartbeat interval plus executor cancellation
grace. If the executor ignores cancellation, the worker raises a fatal
cancellation-timeout error and the OS/container supervisor must terminate the
worker and its per-job sandbox. The control epoch complements queue lease
tokens; it does not replace them, prove exactly-once external side effects, or
replace OS-level browser isolation and network egress enforcement. Production
worker composition enables queue-level enforcement; custom queue adapters
must not be used for hosted execution unless they provide equivalent atomic
claim/heartbeat/acknowledgement/failure fencing.
