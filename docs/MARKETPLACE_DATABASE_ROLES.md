# Marketplace and browser database role boundaries

This document is an operational grant template, not a migration. Adapt role
names, schema names, and privileges to the target PostgreSQL environment.
Never put passwords in SQL files, source control, or CI logs. Deliver
credentials through a secret manager.

## Roles

Use distinct non-superuser roles. None may have BYPASSRLS.

- agentproof_api: authenticated Browser/Marketplace API request handling.
- agentproof_browser_worker: queue dispatch, worker-side run lifecycle,
  approval/resume execution, and read-only Marketplace registry access.
- agentproof_oidc_auth: SELECT-only OIDC subject-to-tenant lookup.
- agentproof_membership_admin: trusted membership provisioning/revocation.
- agentproof_control_plane_ops: audited global browser-execution kill-switch operations.
- agentproof_migrator: ordered schema migrations and object ownership; never
  used as an application credential.

The API and worker credentials must be delivered to separate processes. Use
create_oidc_api_platform for the public API and create_worker_platform for the
private worker. The legacy create_oidc_platform/create_platform factories
construct both sides together and are intended for in-process compatibility
and tests, not as a process-isolation boundary.

## Example role setup

    CREATE ROLE agentproof_api LOGIN NOSUPERUSER NOBYPASSRLS;
    CREATE ROLE agentproof_browser_worker LOGIN NOSUPERUSER NOBYPASSRLS;
    CREATE ROLE agentproof_oidc_auth LOGIN NOSUPERUSER NOBYPASSRLS;
    CREATE ROLE agentproof_membership_admin LOGIN NOSUPERUSER NOBYPASSRLS;
    CREATE ROLE agentproof_control_plane_ops LOGIN NOSUPERUSER NOBYPASSRLS;
    CREATE ROLE agentproof_migrator LOGIN NOSUPERUSER NOBYPASSRLS;

    GRANT USAGE ON SCHEMA public TO
        agentproof_api, agentproof_browser_worker,
        agentproof_oidc_auth, agentproof_membership_admin,
        agentproof_control_plane_ops, agentproof_migrator;

The migration owner should own the tables and functions. Runtime roles must
not own tenant tables and must not have CREATE, ALTER, or DROP privileges.

## Marketplace

Published version metadata and artifacts are globally discoverable to
authenticated Marketplace users. Tenant installation consent is protected
by forced RLS using the transaction-local agentproof.tenant_id setting.

    GRANT SELECT, INSERT ON agentproof_marketplace_versions TO agentproof_api;
    GRANT SELECT ON agentproof_marketplace_versions TO agentproof_browser_worker;

    GRANT SELECT, INSERT, UPDATE
        ON agentproof_marketplace_installation_consents TO agentproof_api;
    GRANT SELECT
        ON agentproof_marketplace_installation_consents TO agentproof_browser_worker;

Do not grant UPDATE or DELETE on agentproof_marketplace_versions. The
immutability trigger is defense-in-depth; privileges should prevent mutation
before the trigger is reached.

## Browser control plane

The API creates runs and outbox rows, reads plans/checkpoints, and manages
approval decisions and resume requests. The worker consumes outbox rows,
updates run/event/approval/resume state, reads immutable plans, and claims
queue jobs. The queue table is shared internal coordination state and is
intentionally not tenant-RLS scoped; it must be inaccessible to API users.

    GRANT SELECT, INSERT, UPDATE
        ON agentproof_browser_runs, agentproof_browser_run_events,
           agentproof_browser_approvals, agentproof_browser_resume_attempts
        TO agentproof_api, agentproof_browser_worker;

    GRANT SELECT ON agentproof_browser_plans TO
        agentproof_api, agentproof_browser_worker;

    GRANT SELECT, INSERT ON agentproof_browser_idempotency
        TO agentproof_api;

    GRANT SELECT, INSERT, UPDATE, DELETE ON agentproof_api_rate_limits
        TO agentproof_api;

    GRANT SELECT ON agentproof_control_plane_flags
        TO agentproof_api, agentproof_browser_worker;
    GRANT SELECT, UPDATE ON agentproof_control_plane_flags
        TO agentproof_control_plane_ops;
    GRANT SELECT, INSERT ON agentproof_control_plane_flag_events
        TO agentproof_control_plane_ops;

    GRANT INSERT ON agentproof_browser_outbox,
        agentproof_browser_resume_outbox TO agentproof_api;
    GRANT SELECT, UPDATE ON agentproof_browser_outbox,
        agentproof_browser_resume_outbox TO agentproof_browser_worker;

    GRANT SELECT, INSERT, UPDATE ON agentproof_browser_jobs
        TO agentproof_browser_worker;

    GRANT SELECT ON agentproof_workflow_checkpoints
        TO agentproof_api, agentproof_browser_worker;
    GRANT INSERT ON agentproof_workflow_checkpoints
        TO agentproof_browser_worker;

    GRANT SELECT, INSERT ON agentproof_browser_resume_cursors,
        agentproof_browser_resume_execution_grants,
        agentproof_egress_capability_nonces
        TO agentproof_browser_worker;

Review these grants against the exact adapter operations and deployment
version before applying them. Some lifecycle operations require additional
UPDATE privileges on approval/resume state; do not broaden grants blindly.
Run the restricted-role integration suite and staging smoke tests using the
actual API and worker credentials.

## OIDC membership

The membership directory is intentionally not tenant-RLS scoped because the
verified issuer/subject lookup happens before tenant selection. Protect it
with database grants instead:

    GRANT SELECT ON agentproof_tenant_memberships TO agentproof_oidc_auth;
    GRANT SELECT, INSERT, UPDATE
        ON agentproof_tenant_memberships TO agentproof_membership_admin;

Do not expose membership provisioning/revocation as unauthenticated routes,
and do not give those privileges to the API runtime or browser worker.

## Validate active roles

Run after connecting with each application credential:

    SELECT current_user, rolsuper, rolbypassrls
    FROM pg_roles WHERE rolname = current_user;

Every application role must report rolsuper = false and rolbypassrls = false.
Verify that API and worker cannot mutate published versions or membership
rows. Verify that a tenant-A consent cannot be read or written in tenant-B
context and that no consent rows are visible without tenant context.

The CI PostgreSQL integration suite tests Marketplace consent RLS using a
restricted non-owner role. It does not replace validation of production
credentials, grants, schema ownership, connection-pool reset behavior, or
migration execution.

## Connection and migration handling

The registry and tenant-scoped stores use transaction-local set_config for
agentproof.tenant_id. Keep this transaction-local; never change it to a
session-wide setting in a pooled connection. The queue itself is global to the
trusted worker pool and intentionally does not use tenant RLS.

create_oidc_api_platform accepts the API, membership, and Marketplace API
DSNs. create_worker_platform accepts the worker and Marketplace worker DSNs.
Both browser-state DSNs must target the same database/schema. The migration
role applies ordered migrations; runtime roles do not create or alter tables.
The agentproof-worker command loads a trusted deployment factory and handles
SIGINT/SIGTERM, but does not supply a sandbox launcher or deployment
supervisor. This is a grant template, not proof that production credentials
have been configured or verified.
