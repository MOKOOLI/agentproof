# Marketplace API (v1 prototype)

**Status:** authenticated FastAPI router implemented; hosted production controls remain incomplete.

## Trust boundaries

- The router requires an injected `identity_resolver` supplied by the host application. It has no anonymous/default identity.
- The resolver must verify the session or token and return `MarketplaceIdentity`. It must derive user, publisher, tenant, and roles from trusted authentication state, never request JSON.
- The host application must mount the router behind TLS and enforce gateway-level body limits, rate limits, CSRF controls where applicable, and tenant authorization.
- Registry publication is not a security certification or permission grant.

## Implemented routes

The router is created with `create_marketplace_router(registry, identity_resolver)` and mounted on a FastAPI application.

### Publish immutable version

`POST /v1/marketplace/agents`

- Requires the authenticated `publisher` role and a verified publisher ID.
- Request body is the raw ZIP archive (`Content-Type: application/zip`).
- The manifest is supplied in the `X-AgentProof-Manifest` header as YAML or JSON.
- The embedded `agentproof.yaml` must match the submitted manifest.
- Manifest publisher identity must match the identity returned by the trusted resolver.
- Enforces a 50 MiB application body limit and a 16 KiB manifest-header limit. The hosting gateway must also reject oversized bodies before buffering.
- Validates archive paths and metadata without extraction or code execution; stores an immutable version and complete artifact SHA-256 digest.

Responses: `201` published, `400` malformed request, `401` authentication failure, `403` role/identity mismatch, `409` immutable version conflict, `413` upload too large, `415` wrong media type, `422` invalid manifest or archive.

### List and inspect

- `GET /v1/marketplace/agents?query=research&publisher_id=publisher-one&limit=50` (authenticated; optional metadata query and publisher filter; limit 1–100)
- `GET /v1/marketplace/agents/{slug}/versions/{version}` (authenticated)

These return metadata only, never artifact bytes.

### Download a pinned artifact

`GET /v1/marketplace/agents/{slug}/versions/{version}/artifact`

Returns immutable ZIP bytes, `X-AgentProof-SHA256`, attachment disposition, `nosniff`, and private no-store headers. Access requires either publisher ownership or a tenant installation consent bound to the exact manifest digest. A mutable `latest` alias is not supported.

### Record installation consent

`POST /v1/marketplace/agents/{slug}/versions/{version}/consent`

Body: `{"manifest_digest":"<sha256>"}`

The tenant and user are taken from the authenticated identity. Extra body fields are rejected. Consent is pinned to the exact manifest digest; a mismatch returns `409`. Consent does not execute or activate the package.\n\n### List installations\n\n`GET /v1/marketplace/installations?limit=100`\n\nReturns only the authenticated tenant’s consent records. The tenant ID is derived from the verified identity, never from a query or request body.

## Not implemented yet

- Hosted identity provider / OAuth / SSO integration and tenant membership administration.
- Search, category/publisher filters, pagination cursors, creator console, and tenant installation listing.
- Durable audit events, idempotency keys, quotas, malware/dependency scanning, sandbox evaluation, signature/provenance verification, revocation, moderation, and billing.
- A PostgreSQL registry adapter for multi-host deployment.

The current router is a functional integration prototype, not a production-ready public Marketplace. Production release remains blocked until the controls above and security integration tests are complete.
