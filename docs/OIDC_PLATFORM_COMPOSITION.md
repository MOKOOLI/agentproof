# OIDC platform composition

create_oidc_platform is the deployment composition helper for the hosted
FastAPI control plane. It connects the existing OIDC JWT verifier to the
PostgreSQL-backed tenant membership directory and passes the same authenticator
to both Marketplace and Browser API routers.

## Configuration

Supply a fixed HTTPS issuer, audience, and HTTPS JWKS URL from deployment
configuration. Supply the PostgreSQL DSN, worker identity, a server-side tenant
enumerator, and a runtime context factory that creates a fresh isolated browser
context with manifest-bound policy enforcement.

The factory does not:
- apply migrations or create database roles/grants;
- configure an identity provider or provision user memberships;
- select a tenant from an untrusted request header or JWT claim;
- create an egress firewall, container boundary, secret vault, or production
  browser isolation guarantee.

Apply migrations, including migrations/0013_tenant_memberships.sql, before
startup. Restrict membership-table access to a dedicated authentication
service role. Do not give membership provisioning privileges to browser
workers.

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
