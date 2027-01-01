# Separate API and worker process deployment

AgentProof now exposes API-only and worker-only composition factories. Use them
when deploying separate processes with separate database credentials. The
older create_oidc_platform/create_platform factories still construct both
sides together for backward-compatible in-process and test deployments; they
are not a process-isolation boundary.

## Package extras

Install the API environment with agentproof[marketplace-api,auth,postgres].
Install the worker environment with agentproof[postgres]; add the browser
extra when the deployment runtime uses the built-in Playwright integration.
The deployment-owned runtime package and its system browser dependencies must
also be installed in the worker image.

## API process

The public API process should receive only:
- the API browser-state DSN;
- the OIDC membership lookup DSN;
- the Marketplace API DSN;
- OIDC issuer, audience, and JWKS configuration.

A deployment-owned API module can construct the app:

    import os
    from agentproof.platform import create_oidc_api_platform

    components = create_oidc_api_platform(
        dsn=os.environ["AGENTPROOF_API_DATABASE_URL"],
        membership_dsn=os.environ["AGENTPROOF_OIDC_DATABASE_URL"],
        marketplace_api_dsn=os.environ["AGENTPROOF_MARKETPLACE_API_DATABASE_URL"],
        issuer=os.environ["AGENTPROOF_OIDC_ISSUER"],
        audience=os.environ["AGENTPROOF_OIDC_AUDIENCE"],
        jwks_url=os.environ["AGENTPROOF_OIDC_JWKS_URL"],
    )
    app = components.app

Serve that module with the organization's ASGI server and TLS-terminating
gateway. Do not add worker credentials to the API process environment.

## Worker process

The worker process should receive only:
- the worker browser-state DSN (same database/schema as API DSN, different role);
- the read-only Marketplace worker DSN;
- trusted worker identity and runtime configuration.

The deployment package must provide a runtime context factory that creates a
fresh isolated browser context and policy engine for every execution, plus a
trusted server-side tenant enumerator. These are not supplied by the core
library.

A deployment-owned worker module can construct the worker:

    import os
    from agentproof.platform import create_worker_platform
    from deployment_runtime import build_runtime_context_factory, trusted_tenant_ids

    def build():
        return create_worker_platform(
            dsn=os.environ["AGENTPROOF_WORKER_DATABASE_URL"],
            marketplace_worker_dsn=os.environ["AGENTPROOF_MARKETPLACE_WORKER_DATABASE_URL"],
            runtime_context_factory=build_runtime_context_factory(),
            tenant_ids=trusted_tenant_ids,
            worker_id=os.environ["AGENTPROOF_WORKER_ID"],
        )

Set the trusted factory path in the worker environment:

    AGENTPROOF_WORKER_FACTORY=deployment.worker:build

Then run:

    agentproof-worker

The entry point imports only the fixed deployment-owned module configured in
AGENTPROOF_WORKER_FACTORY. Never derive that value from a request, agent
manifest, Marketplace package, browser page, or other untrusted input.
SIGINT and SIGTERM request graceful shutdown through BrowserWorkerService's
stop event. The worker process must be supervised by the deployment platform.

## Database and network boundaries

- API and worker DSNs must target the same database/schema because both
  processes operate on the same tenant-scoped run and approval records.
- Use separate non-owner, NOSUPERUSER, NOBYPASSRLS credentials. Apply
  migrations with a separate migration owner; runtime processes must not have
  CREATE, ALTER, or DROP privileges.
- API users must not have access to the worker queue table. Only the worker
  role can claim and mutate queue jobs.
- OIDC membership lookup is SELECT-only. Membership provisioning is a
  separate trusted administrative workflow.
- Marketplace API publication and installation consent are separate from
  read-only worker registry access.
- The worker process must remain on a private network. Do not expose its
  service or queue operations publicly.

## Not a production sandbox guarantee

The worker process entry point supplies lifecycle and signal handling only.
It does not implement OS-level per-job isolation, a default-deny egress
firewall, DNS-rebinding defenses, secret vaulting, forced browser cleanup, or
a production runtime context factory. Those controls still require
implementation and deployment evidence. Keep public browser execution NO-GO
until the production-readiness checklist is satisfied.


## Optional private platform management service

The durable worker-control router is not mounted by the public API factory.
If a deployment needs remote pause/resume, build a separate private ASGI
application and mount only the router returned by
`create_worker_control_router`. Supply:

- a PostgresWorkerControlStore using a dedicated control credential;
- the existing trusted OIDC IdentityResolver, which returns a
  MarketplaceIdentity with the platform_admin role and the reserved platform
  tenant ID;
- a PostgresBrowserRateLimiter using the shared rate-limit database/schema;
- the reserved platform tenant ID from trusted deployment configuration.

Do not reuse the worker's read-only credential for control mutations or the
public API credential for platform control. Do not expose the management
service on the public internet; use private ingress, TLS, administrator
provisioning, and audited secret rotation. This deployment is not generated
or enabled automatically by AgentProof.


## Kubernetes sandbox template

The repository includes an illustrative per-job Pod template and default-deny egress policy under `deploy/kubernetes/`. These are deployment inputs only: AgentProof does not yet create or supervise one Pod per run. Follow `deploy/kubernetes/README.md` and retain the NO-GO release gate until actual cluster enforcement and adversarial staging evidence exist.
