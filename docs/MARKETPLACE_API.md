# Marketplace API (v1 prototype)

**Status:** authenticated FastAPI router and SQLite/PostgreSQL registry adapters
are implemented. Hosted identity-provider configuration, least-privilege
production grants, moderation, and public Marketplace operations remain
incomplete.

## Trust boundaries

- The router requires an injected \`identity_resolver\`; it has no anonymous
  identity mode.
- The resolver must derive user, publisher, tenant, and roles from trusted
  authentication state, never request JSON.
- The host must mount the router behind TLS and enforce gateway-level request
  limits, rate limits, CSRF controls where applicable, and tenant authorization.
- A registry listing is untrusted publisher metadata, not a security
  certification or permission grant.
- The PostgreSQL registry uses forced RLS for tenant installation consent.
  Application roles must not have \`BYPASSRLS\`; deployment grants are not
  provisioned by the migration.

## Implemented routes

The router is created with
\`create_marketplace_router(registry, identity_resolver)\`.

### Publish immutable version

\`POST /v1/marketplace/agents\`

- Requires the authenticated \`publisher\` role and a verified publisher ID.
- Request body is a raw ZIP archive (\`Content-Type: application/zip\`).
- Manifest is supplied in \`X-AgentProof-Manifest\` as YAML or JSON.
- Embedded \`agentproof.yaml\` must match the submitted manifest.
- Manifest publisher identity must match the trusted resolver.
- Enforces a 50 MiB application body limit and 16 KiB manifest-header limit.
  The hosting gateway must reject oversized bodies before buffering.
- Inspects archive paths and metadata without extracting or executing package
  code; stores an immutable version and SHA-256 artifact digest.

Responses: \`201\` published, \`400\` malformed request, \`401\` authentication
failure, \`403\` role/identity mismatch, \`409\` immutable version conflict,
\`413\` upload too large, \`415\` wrong media type, \`422\` invalid manifest or
archive.

### List and inspect

- \`GET /v1/marketplace/agents?query=research&publisher_id=publisher-one&limit=50\`
  (authenticated; optional text query and publisher filter; limit 1–100).
- \`GET /v1/marketplace/agents/{slug}/versions/{version}\` (authenticated).
- \`GET /v1/marketplace/installations?limit=100\` (authenticated, current tenant).

These return metadata only, never artifact bytes. Search is currently a bounded
manifest-text query, not a full-text/category search service. Listing uses a
bounded limit, not cursor pagination.

### Download a pinned artifact

\`GET /v1/marketplace/agents/{slug}/versions/{version}/artifact\`

Returns immutable ZIP bytes, \`X-AgentProof-SHA256\`, attachment disposition,
\`nosniff\`, and private no-store headers. Access requires publisher ownership
or tenant installation consent bound to the exact manifest digest. The stored
artifact digest is verified again at download. A mutable \`latest\` alias is
not supported.

### Record installation consent

\`POST /v1/marketplace/agents/{slug}/versions/{version}/consent\`

Body: \`{"manifest_digest":"<sha256>"}\`

Tenant and user come from the authenticated identity. Extra body fields are
rejected. Consent is pinned to the exact manifest digest; a mismatch returns
\`409\`. Consent does not execute or activate the package.

## Not implemented yet

- A configured production identity provider, SSO/MFA, account recovery, and
  tenant membership administration UI/workflow.
- Cursor pagination, category/tag filters, a creator console, and publisher
  analytics.
- Durable publication audit, idempotency keys, quotas, malware/dependency
  scanning, sandbox evaluation, signature/provenance verification, revocation,
  moderation, and billing.
- Production database grants and role-separated connection configuration.

The PostgreSQL adapter and migration exist, and the consent table has forced
RLS. This does not mean production database roles have been provisioned or
verified. See [Marketplace and database role boundaries](MARKETPLACE_DATABASE_ROLES.md).

The current router is a functional integration prototype, not a
production-ready public Marketplace. Public release remains blocked until the
controls above and the production-readiness gates are evidenced.
