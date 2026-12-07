# Marketplace Registry API Contract (v1 draft)

**Status:** implementation contract for the next API layer. The current
`SQLiteAgentRegistry` is a Python storage service, not an HTTP API.

## Trust boundaries

- Authentication is performed by the platform identity provider.
- The API derives `publisher_id`, `tenant_id`, and `user_id` from the
  verified session/token. Request JSON must never choose these identities.
- Every endpoint requires TLS in hosted deployments.
- Marketplace metadata and package contents remain untrusted after publication.
- Registry publication is not a security certification or permission grant.

## Endpoints

### Publish immutable version

`POST /v1/marketplace/agents`

Authenticated role: publisher.

Request: multipart upload containing `agentproof.yaml` and the package archive.

Processing:
1. Enforce request, archive, file-count, and decompressed-size limits at gateway and service.
2. Parse the manifest using safe YAML and strict schema validation.
3. Require manifest publisher ID to equal the authenticated publisher ID.
4. Inspect ZIP paths and metadata without extracting or executing files.
5. Require embedded manifest to equal the submitted manifest.
6. Calculate SHA-256 over the complete uploaded artifact.
7. Insert the immutable `slug + version` record transactionally.
8. Emit an audit event with publisher, package digest, manifest digest, and result.

Responses:
- `201`: immutable version published.
- `409`: slug/version already exists.
- `413`: package exceeds configured limits.
- `422`: manifest or archive invalid.
- `401/403`: unauthenticated or publisher not authorized.

### List and inspect versions

- `GET /v1/marketplace/agents?query=&category=&publisher=&limit=&cursor=`
- `GET /v1/marketplace/agents/{slug}/versions/{version}`

Only published, non-revoked versions are listed publicly. Detail responses
include the exact manifest, requested permissions, package digest, publisher
identity, publication time, and security-review state. Do not expose private
artifact bytes through listing/detail endpoints.

### Download a pinned artifact

`GET /v1/marketplace/agents/{slug}/versions/{version}/artifact`

The caller must be authenticated and authorized for the requested artifact.
Return the immutable bytes with their SHA-256 digest and safe content headers.
Never resolve a mutable `latest` alias for an execution request.

### Record installation consent

`POST /v1/tenants/{tenant_id}/installations`

The service derives tenant membership and user identity from the authenticated
session, then records consent for an exact `slug`, `version`, and
`manifest_digest`. A digest mismatch returns `409` and requires the user to
review the changed permissions. Consent does not itself execute or activate
the agent.

### List tenant installations

`GET /v1/tenants/{tenant_id}/installations`

Returns only installations visible to the authenticated tenant. Every
installation is pinned to an immutable version and manifest digest.

## Mandatory controls

- Per-user, per-tenant, and per-publisher rate limits and upload quotas.
- Request-size enforcement before buffering the upload.
- Idempotency keys for publish and installation operations.
- CSRF protection when cookie-based browser sessions are used.
- Strict content types; no inline rendering of uploaded HTML or SVG.
- Audit records for publish, download, consent, revoke, and review transitions.
- Malware/dependency scanning and sandbox evaluation before a package is
  marked eligible for public discovery.
- Signed provenance attestations and key rotation for production release.
- Revocation hides a version from new installs but never rewrites its bytes;
  existing installations require an explicit tenant-visible update/revoke flow.
- Search indexes contain sanitized metadata only, never executable package
  content or secrets.

## Release gates

A hosted Marketplace API is not production-ready until authentication,
authorization, tenant isolation, quotas, artifact scanning, signature
verification, durable audit, revocation, and integration tests are implemented.
