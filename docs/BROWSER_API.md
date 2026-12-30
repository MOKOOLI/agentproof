# Browser API: authenticated runs and plans

The hosted Browser API is tenant-scoped and uses the same OIDC identity
resolver as the Marketplace API. A run is visible to its creator and to
tenant administrators. Other users in the same tenant receive 404 for
another user's run, plan, events, approvals, and cancellation endpoint.

## Create a run with a plan

When create_browser_router is configured with a PostgreSQL plan store (as in
create_api_platform/create_oidc_api_platform), POST /v1/browser/runs requires
a declarative steps array and an Idempotency-Key header. Run row, immutable
plan, audit events, outbox notification, and idempotency reservation are
written in one PostgreSQL transaction. A worker cannot claim a run before
its plan exists.

Example request:

    Idempotency-Key: browser-run-001

    {
      "agent_slug": "web-research",
      "agent_version": "1.0.0",
      "steps": [
        {"action": "navigate", "url": "https://docs.example.com/guide"},
        {"action": "read_page"}
      ],
      "max_actions": 20,
      "max_duration_seconds": 600,
      "max_page_chars": 12000
    }

The idempotency key must contain 8-128 URL-safe characters. It is scoped to
the authenticated tenant and user and retained for 24 hours. Repeating the
same canonical request with the same key returns the original run and sets
idempotent_replay=true. Reusing the key with a different request returns 409.
The request digest binds the authenticated identity, exact manifest digest,
normalized steps, and budgets. Expired keys are removed when that user next
creates a run. Idempotency prevents duplicate run creation; it is not a
rate-limit or abuse-control system.

Only two plan actions are currently accepted:
- navigate with exactly one HTTPS URL;
- read_page with no extra fields.

Navigation URLs must use the default HTTPS port, contain no embedded
credentials, and target a hostname declared in the exact published manifest's
permissions.domains. The plan store also requires the first step to navigate,
bounds plan size, and binds the plan to the immutable manifest digest. The
trusted executor re-loads the plan and published artifact before execution.
No arbitrary Python, JavaScript, shell, or user-supplied code is executed by
this plan format.

The API returns the run plus plan_digest, manifest_digest, step_count, and
idempotent_replay. If plan validation or insertion fails, the run, audit
events, plan, outbox row, and idempotency reservation all roll back. Missing
steps or a host outside the manifest ceiling are rejected before a run is
created. Hosted run creation without an Idempotency-Key returns 428.

## Read and control a run

- GET /v1/browser/runs lists the caller's runs; tenant administrators can
  list all runs in their tenant.
- GET /v1/browser/runs/{run_id} reads a run for its creator or tenant admin.
- GET /v1/browser/runs/{run_id}/plan returns the immutable plan for an
  authorized reader.
- GET /v1/browser/runs/{run_id}/events returns paginated audit events.
- GET /v1/browser/runs/{run_id}/events/stream streams events for an authorized
  reader.
- POST /v1/browser/runs/{run_id}/cancel is available to the creator or tenant
  admin.
- GET /v1/browser/runs/{run_id}/approvals is available to the creator or
  tenant admin.
- Approval decisions and resume remain tenant-admin operations and still
  require the current approval/request digests.

Unknown or unauthorized run IDs are intentionally indistinguishable (404) to
prevent same-tenant run ID enumeration. Tenant administrators do not gain
cross-tenant access; PostgreSQL RLS still applies.

## Planning boundary

This API accepts a declarative browser plan; it does not yet turn a natural
language objective into a plan. A future trusted planner may produce these
steps, but it must be treated as untrusted input and pass the same schema,
manifest, policy, approval, and egress checks. Do not expose a generic
arbitrary-code execution endpoint as a shortcut.

The current action set is intentionally small and read-oriented. Write,
purchase, submit, send, delete, or other external side-effect actions are not
part of this API contract.
