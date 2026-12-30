# OIDC platform composition

create_oidc_platform is the deployment composition helper for the hosted
FastAPI control plane. It connects the OIDC JWT verifier to the PostgreSQL
tenant membership directory and passes the same authenticator to both
Marketplace and Browser API routers.

## Configuration

Supply a fixed HTTPS issuer, audience, and HTTPS JWKS URL from deployment
configuration. Supply the primary PostgreSQL DSN, worker identity, a
server-side tenant enumerator, and a runtime context factory that creates a
fresh isolated browser context with manifest-bound policy enforcement.

Optional connection strings support partial role separation:

- membership_dsn: a dedicated OIDC membership lookup role (normally SELECT
  only).
- marketplace_api_dsn: Marketplace API role for immutable package publication
  and tenant consent writes.
- marketplace_worker_dsn: read-only Marketplace role used by normal and
  approval-resume executors.

When omitted, these values fall back to the primary dsn for backward
compatibility. The primary dsn still configures browser run, plan, approval,
queue, and outbox stores; this factory does not yet split those credentials
between API and worker processes.

The factory does not:
- apply migrations or create database roles/grants;
- configure an identity provider or provision user memberships;
- select a tenant from an untrusted request header or JWT claim;
- create an egress firewall, container boundary, secret vault, or production
  browser isolation guarantee.

Apply migrations, including migrations/0013_tenant_memberships.sql, before
startup. Restrict membership-table access to the dedicated authentication
service role. Do not give membership provisioning privileges to browser
workers. See MARKETPLACE_DATABASE_ROLES.md for the least-privilege grant
template and its remaining deployment limitations.

## Tenant selection and revocation

A subject with one active membership resolves automatically. A subject with
multiple active memberships fails closed until a trusted tenant-selection
workflow is implemented; this factory intentionally does not infer a tenant.
Membership is read during every authenticated request, so revocation is
effective without waiting for token expiry.

## Example

    from agentproof.platform import create_oidc_platform

    components = create_oidc_platform(
        dsn=DATABASE_URL,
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

Install the optional dependencies agentproof[marketplace-api,auth,postgres].
The process must run behind TLS termination and must not expose the worker
service as a public endpoint. The caller remains responsible for process
lifecycle, secret delivery, migration execution, and infrastructure isolation.
