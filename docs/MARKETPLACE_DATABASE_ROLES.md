# Marketplace and database role boundaries

This document is an operational grant template, not a migration. Adapt schema
names, role names, secret delivery, and deployment ownership to the target
PostgreSQL environment. Never put passwords in SQL files, source control, or CI
logs. Use a secret manager or the platform's protected database credential
mechanism.

## Required separation

Use distinct, non-superuser roles. None may have BYPASSRLS. The examples below
show the minimum Marketplace and membership privileges; the browser
control-plane tables need their own reviewed grants before deployment.

- API runtime: publishes immutable versions and manages tenant installation
  consent. It does not administer OIDC memberships.
- Browser worker: reads pinned agent metadata, artifacts, and consent. It
  cannot publish packages or change tenant consent or memberships.
- OIDC authentication runtime: reads the membership directory to resolve the
  verified issuer/subject pair. It cannot provision or revoke memberships.
- Membership administrator: provisions and revokes membership rows through
  a trusted administrative workflow. It is not used by browser workers or
  general API request handlers.
- Migration owner: applies ordered migrations and owns schema objects. It is
  never used as an application credential.

## Example role setup

Run as a database administrator, then grant login credentials through the
deployment secret manager. These roles intentionally have no passwords here.

    CREATE ROLE agentproof_api LOGIN NOSUPERUSER NOBYPASSRLS;
    CREATE ROLE agentproof_worker LOGIN NOSUPERUSER NOBYPASSRLS;
    CREATE ROLE agentproof_oidc_auth LOGIN NOSUPERUSER NOBYPASSRLS;
    CREATE ROLE agentproof_membership_admin LOGIN NOSUPERUSER NOBYPASSRLS;

    GRANT USAGE ON SCHEMA public TO
        agentproof_api, agentproof_worker,
        agentproof_oidc_auth, agentproof_membership_admin;

The PostgreSQL Marketplace registry is created by migration
0002_marketplace_registry.sql. Published version metadata and package bytes
are globally discoverable to authenticated Marketplace users, but versions
are immutable. Tenant installation consent is protected by forced row-level
security using the transaction-local agentproof.tenant_id setting.

    GRANT SELECT, INSERT ON agentproof_marketplace_versions TO agentproof_api;
    GRANT SELECT ON agentproof_marketplace_versions TO agentproof_worker;

    GRANT SELECT, INSERT, UPDATE
        ON agentproof_marketplace_installation_consents TO agentproof_api;
    GRANT SELECT
        ON agentproof_marketplace_installation_consents TO agentproof_worker;

Do not grant UPDATE or DELETE on agentproof_marketplace_versions. The
immutability trigger is defense-in-depth; privileges should prevent mutation
before the trigger is reached. The consent table is tenant-scoped, so only
roles that establish a trusted transaction-local tenant setting may access it.

The OIDC membership directory is intentionally not tenant-RLS scoped because
the verified issuer/subject lookup happens before tenant selection. Protect it
with database grants instead:

    GRANT SELECT ON agentproof_tenant_memberships TO agentproof_oidc_auth;
    GRANT SELECT, INSERT, UPDATE
        ON agentproof_tenant_memberships TO agentproof_membership_admin;

The membership administrator must be a separate trusted control-plane
identity. Do not expose provision_membership or revoke_membership as
unauthenticated routes, and do not give those privileges to the API runtime or
browser worker.

## Validate the active role

Run these checks after connecting with each application credential:

    SELECT current_user, rolsuper, rolbypassrls
    FROM pg_roles WHERE rolname = current_user;

Every application role must report rolsuper = false and rolbypassrls = false.
Verify that the API and worker roles cannot mutate published versions or
membership rows. Verify that a tenant-A consent cannot be read or written
while the connection is scoped to tenant B, and that no consent rows are
visible without tenant context.

The CI PostgreSQL integration suite exercises the Marketplace consent policy
using a restricted non-owner role. Passing that test is useful evidence of
policy behavior, but it does not replace validation of the actual production
credentials, grants, schema ownership, connection pool reset behavior, or
migration process.

## Connection handling

The registry sets agentproof.tenant_id with PostgreSQL's transaction-local
set_config(..., true). Keep this setting transaction-local; never replace it
with a session-wide setting in a pooled connection. Ensure connection pools
rollback/close failed transactions before reuse. The API and worker should use
separate credentials even if they share the same PostgreSQL cluster.

create_oidc_platform now accepts membership_dsn, marketplace_api_dsn, and
marketplace_worker_dsn. The browser run, plan, approval, queue, and outbox
stores still share the primary dsn. Full API/worker database role separation
therefore remains incomplete; do not claim that this factory alone enforces
all least-privilege roles. Keep the hosted service private until the remaining
browser-store credential boundaries are implemented and tested.
