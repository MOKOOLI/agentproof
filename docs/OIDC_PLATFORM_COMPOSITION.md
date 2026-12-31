# OIDC platform composition

create_oidc_api_platform is the production-oriented composition helper for
the authenticated FastAPI control plane. It connects the OIDC JWT verifier
to the PostgreSQL tenant membership directory and passes the same
authenticator to both Marketplace and Browser API routers.

## Connection configuration

Supply a fixed HTTPS issuer, audience, and HTTPS JWKS URL from deployment
configuration. Supply the API PostgreSQL DSN and optional dedicated
membership and Marketplace API DSNs.

- dsn: API-side browser run, plan, approval, and resume stores.
- membership_dsn: dedicated OIDC membership lookup role (normally SELECT-only).
- marketplace_api_dsn: publisher/API registry connection.

The public API process does not construct worker stores, queue, dispatcher,
or browser executors. Do not supply it with worker credentials.

## Separate worker process

Use create_worker_platform for the worker process. It receives only the
worker database DSN, optional read-only Marketplace worker DSN, worker ID,
trusted tenant enumerator, and runtime context factory. Its DSN must address
the same database/schema as the API DSN but authenticate as the worker role.

The worker factory is deployment-owned code and must supply a fresh isolated
browser context and policy engine for each execution. The core package does
not provide a production runtime context factory or sandbox launcher.

## What the factories do not do

- apply migrations or create database roles/grants;
- configure an identity provider or provision user memberships;
- select a tenant from an untrusted request header or JWT claim;
- create an egress firewall, container boundary, secret vault, or production
  browser isolation guarantee;
- provision or supervise the API/worker infrastructure.

Apply all ordered migrations 0001 through 0016 in numeric order before startup. Migration
0001 creates the shared queue table; the queue adapter checks for the table
and does not create or alter schema at runtime. Restrict membership-table
access to the dedicated authentication service role. Do not give membership
provisioning privileges to browser workers.

See MARKETPLACE_DATABASE_ROLES.md and WORKER_DEPLOYMENT.md for role and
process setup. These documents are templates, not evidence that production
credentials or firewall rules have been configured.

## Tenant selection and revocation

A subject with one active membership resolves automatically. A subject with
multiple active tenant memberships fails closed until a trusted tenant
selection workflow is implemented; the factory intentionally does not infer
a tenant. Membership is read during every authenticated request, so
revocation is effective without waiting for token expiry.

## API example

    from agentproof.platform import create_oidc_api_platform

    components = create_oidc_api_platform(
        dsn=API_DATABASE_URL,
        membership_dsn=OIDC_READONLY_DATABASE_URL,
        marketplace_api_dsn=MARKETPLACE_API_DATABASE_URL,
        issuer=OIDC_ISSUER,
        audience=OIDC_AUDIENCE,
        jwks_url=OIDC_JWKS_URL,
    )
    app = components.app

Install agentproof[marketplace-api,auth,postgres]. Run the API and worker as
separate processes with separate secret sets. Keep the worker process on a
private network and supervise it with the deployment platform.
