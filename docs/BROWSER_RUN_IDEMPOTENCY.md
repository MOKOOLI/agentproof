# Browser run idempotency contract

**Status: runtime implementation merged in PR #26.** The optional `Idempotency-Key` contract is available when migration 0014 has been applied and the API database role has the documented SELECT/INSERT grant. This does not lift the separate NO-GO gate for hosted browser execution; per-job OS isolation and enforced network egress are still required.

## Required request behavior

- The current rollout accepts an optional `Idempotency-Key` header on browser run creation for backwards compatibility. When present, it must be 1–128 safe ASCII characters. Requests without the header retain the existing non-idempotent behavior.
- Scope a key by the authenticated tenant and authenticated user. Never accept either identity from request JSON.
- Hash the key with SHA-256 before persistence. Never persist the raw key.
- Canonicalize the validated request after schema validation and manifest/consent resolution. Hash the canonical representation with SHA-256. Do not hash raw JSON bytes, since key ordering and insignificant whitespace must not change the identity of a request.
- Same scope + same key + same request digest: return the original run and plan, without creating another event or outbox item.
- Same scope + same key + different request digest: return HTTP 409 without disclosing the original request.
- Different users or tenants may use the same client key without collision.

## Transaction and concurrency requirements

The idempotency ledger row, run, immutable plan, initial audit events, and outbox notification must be committed in one PostgreSQL transaction. A failed validation or failed insert must leave none of these records behind.

Concurrent requests for the same scoped key must serialize in PostgreSQL (for example, a transaction-scoped advisory lock derived from the full scope and key digest, followed by a ledger lookup). A process-local mutex is insufficient for multi-host API deployments. A unique primary key remains the final race-condition defense.

The ledger's run_id references the created run. Runtime writes a 30-day `expires_at` retention marker, but no cleanup or key-reuse behavior is enabled: an expired record continues to replay/conflict until it is safely removed under a future documented policy. Expiry must never cause a second execution while the original run is active.

## SQLite compatibility

The SQLite adapter must implement the same observable semantics using a transaction and a unique (tenant_id, user_id, key_digest) constraint. It must not claim cross-host concurrency guarantees. PostgreSQL is the required adapter for multi-host API deployments.

## Acceptance tests required before feature completion

- Repeated request with same key and same canonical body returns the same run ID and plan digest.
- Repeated request creates no additional run, event, plan, or outbox row.
- Same key with changed body returns 409.
- Same key across distinct users/tenants does not collide.
- Parallel requests across separate database connections create exactly one run.
- A forced failure during the final ledger insert rolls back the run, plan, events, outbox, and ledger as one transaction (PostgreSQL and SQLite).
- Invalid manifest, missing tenant consent, or invalid plan does not consume the key.
- RLS denies cross-tenant lookup and mutation using a non-owner role without BYPASSRLS.
- SQLite tests verify same-key replay and changed-body conflict.

## Security boundary

An idempotency key is not authentication, authorization, or an approval. Every replay must authenticate the caller and re-check current tenant membership and run visibility before returning the original result. Idempotency must never bypass current policy DENY or tenant revocation.
