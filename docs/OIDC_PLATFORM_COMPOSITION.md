# OIDC platform composition

create_oidc_platform is the deployment composition helper for the hosted
FastAPI control plane. It connects the OIDC JWT verifier to the PostgreSQL
tenant membership directory and passes the same authenticator to both
Marketplace and Browser API routers.

## Connection configuration

Supply a fixed HTTPS issuer, audience, and HTTPS JWKS URL from deployment
configuration. Supply a primary PostgreSQL DSN, worker identity, trusted
server-side tenant enumerator, and runtime context factory that creates a
fresh isolated browser context with manifest-bound policy enforcement.

Optional connection strings separate credentials:

- membership_dsn: dedicated OIDC membership lookup role (normally SELECT-only).
- dsn: API-side browser run, plan, approval, and resume stores.
- worker_dsn: worker-side copies of browser state stores, queue, and outbox.
  It must target the same database/schema as dsn but use a separate role.
- marketplace_api_dsn: publisher/API registry connection.
- marketplace_worker_dsn: read-only Marketplace registry connection used by
  normal and approval-resume executors.

When omitted, optional DSNs fall back to the compatible legacy dsn behavior.
The composition factory builds both API and worker components in one process;
it does not start or supervise a separate worker process.

## What the factory does not do

- apply migrations or create database roles/grants;
- configure an identity provider or provision user memberships;
- select a tenant from an untrusted request header or JWT claim;
- create an egress firewall, container boundary, secret vault, or production
  browser isolation guarantee;
- supervise a production API/worker process pair.

Apply migrations 0001 through 0013 in numeric order before startup. Migration
0001 creates the shared queue table; the queue adapter checks for the table
and does not create or alter schema at runtime. Restrict membership-table
access to the dedicated authentication service role. Do not give membership
provisioning privileges to browser workers.

See MARKETPLACE_DATABASE_ROLES.md for the grant template. It is not a
substitute for testing the actual deployed credentials and RLS behavior.

## Tenant selection and revocation

A subject with one active membership resolves automatically. A subject with
multiple active tenant memberships fails closed until a trusted tenant
selection workflow is implemented; this factory intentionally does not infer
a tenant. Membership is read during every authenticated request, so
revocation is effective without waiting for token expiry.

## Example

    from agentproof.platform import create_oidc_platform

    components = create_oidc_platform(
        dsn=API_DATABASE_URL,
        worker_dsn=WORKER_DATABASE_URL,
        membership_dsn=OIDC_READONLY_DATABASE_URL,
        marketplace_api_dsn=MARKETPLACE_API_DATABASE_URL,
        marketplace_worker_dsn=MARKETPLACE_WORKER_DATABASE_URL,
        issuer=OIDC_ISSUER,
        audience=OIDC_AUDIENCE,
        jwks_url=OIDC_JWKS_URL,
        runtime_context_factory=runtime_context_factory,
        tenant_ids=trusted_tenant_ids,
        worker_id=WORKER_ID,
    )
    app = components.app

Install agentproof[marketplace-api,auth,postgres]. Run the worker service in a
separate private process using the worker components and a supervised
lifecycle. Keep the worker service off the public API network. The caller
remains responsible for TLS termination, secret delivery, migration
execution, process lifecycle, and infrastructure isolation.
