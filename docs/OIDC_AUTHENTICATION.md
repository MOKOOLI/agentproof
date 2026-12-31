# OIDC authentication adapter

AgentProof exposes framework-neutral authorization primitives and accepts a
trusted identity resolver in its FastAPI routers. This module supplies a
reusable OIDC bearer-token verifier; it does **not** select or configure an
identity provider, create accounts, or replace the tenant membership database.

## Security contract

- Configure an exact HTTPS issuer, API audience, and HTTPS JWKS endpoint from
  deployment-controlled settings.
- Only RS256 and ES256 JWT signatures are accepted. The signing key is selected
  by `kid` through the configured JWKS endpoint; PyJWT verifies the signature.
- `iss`, `aud`, `sub`, `iat`, and `exp` are required and validated. Tokens are
  limited to a configured maximum lifetime (one hour by default), with bounded
  clock leeway and token size.
- The adapter accepts only the `Authorization: Bearer` header. It does not
  accept tokens in query strings, request bodies, or arbitrary cookies.
- The token subject is passed with the configured issuer to a server-side
  membership resolver. Tenant ID, publisher ID, and roles in JWT claims are
  deliberately ignored. The resolver must query trusted membership state and
  return an active `MarketplaceIdentity` whose `user_id` equals the OIDC
  subject and whose tenant/roles come from the server-side source.
- Membership should be checked on every request so removal or role revocation
  takes effect without waiting for the JWT to expire.

The generic verifier is an integration component, not evidence that an
identity provider, account recovery, MFA policy, session revocation, or
production tenant administration has been deployed.

## Install

```sh
pip install 'agentproof[auth,marketplace-api,postgres]'
```

## Wire it into the control plane

```python
from agentproof.oidc_auth import OIDCAuthenticator
from agentproof.platform import create_platform

# Implement this callback using the application's trusted membership store.
# Never copy tenant or role claims from the JWT into MarketplaceIdentity.
def resolve_active_membership(issuer: str, subject: str):
    return membership_repository.get_active_identity(
        issuer=issuer,
        subject=subject,
    )

authenticator = OIDCAuthenticator(
    issuer="https://identity.example.com/",
    audience="agentproof-api",
    jwks_url="https://identity.example.com/.well-known/jwks.json",
    membership_resolver=resolve_active_membership,
)

components = create_platform(
    dsn=database_dsn,
    identity_resolver=authenticator,
    runtime_context_factory=runtime_context_factory,
    tenant_ids=trusted_tenant_provider,
    worker_id="control-plane-worker-1",
)
```

The example's provider URL, database DSN, and callbacks are placeholders. Do
not deploy it until the provider configuration, membership implementation,
TLS termination, secret handling, role lifecycle, rate limiting, and
PostgreSQL RLS configuration have been reviewed and tested.

## Operational notes

PyJWT's JWKS client caches the signing-key set for five minutes and uses a
five-second network timeout. Rotation should publish overlapping keys during
the cache window. A failed JWKS lookup or invalid token fails closed. Avoid
logging Authorization headers, raw JWTs, signing keys, or token claims.
