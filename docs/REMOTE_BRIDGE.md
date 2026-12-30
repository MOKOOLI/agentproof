# Secure outbound remote browser bridge

**Status:** protocol/client prototype. The client can initiate an authenticated outbound WSS session and dispatch signed read-only commands to an existing local relay. A hosted bridge server, durable shared replay store, production key management, and deployment validation are not included.

## Why outbound only

The local browser relay remains bound to loopback. The remote bridge connects outward over TLS WebSockets (WSS), so the user's machine does not need an inbound port, public IP, reverse proxy, or exposure of localhost. The bridge must never publish the local relay token or bind the relay to a non-loopback interface.

## Command envelope

Version 1 commands contain:

- command ID, tenant ID, run ID, and action;
- a small JSON payload;
- issued-at and expiry timestamps;
- a cryptographically random nonce;
- HMAC-SHA256 signature over canonical JSON.

The client verifies the signature in constant time, checks the exact tenant/run binding, enforces a short lifetime and clock-skew bound, rejects unknown fields, and atomically consumes the nonce before dispatch. Commands are limited to `status`, `read_page`, and `navigate`. The bridge does not accept arbitrary Python, JavaScript, shell commands, cookies, credentials, or write actions.

Navigation is HTTPS-only and is passed to the existing local relay, which independently enforces its own exact host allowlist and AgentProof policy. The bridge's URL check is an additional validation layer, not a replacement for relay authorization.

## Transport

The client requires a `wss://` endpoint and a separate connection bearer token. It validates the server TLS certificate using the platform trust store, sends the bearer token only in the WebSocket Authorization header, caps incoming message size, and reconnects after transport failure. It does not log command contents, bearer tokens, signatures, or page text.

The bearer token authenticates the client to the bridge service. The HMAC signing key authenticates commands from the bridge service to the client. These keys must be distinct, randomly generated, stored in a secret manager, rotated, and revocable. Never put either key in source control, prompts, browser pages, or logs.

## Replay storage and production requirements

`InMemoryReplayStore` exists only for local tests and single-process development. It is not a distributed replay defense. A hosted bridge must inject a durable shared replay store with an atomic uniqueness constraint on tenant, run, and nonce, plus expiry cleanup. A PostgreSQL implementation should use a dedicated table with RLS and immutable consumption records.

Before production use, also implement and verify:

1. Hosted WSS server authentication, per-device enrollment, revocation, and short-lived connection credentials.
2. Durable replay storage shared across all bridge instances.
3. Per-device key provisioning, rotation, revocation, and secure local storage.
4. Server-side tenant/run authorization and capability issuance.
5. Bounded command/result schemas, rate limits, concurrency limits, and backpressure.
6. Heartbeat, disconnect, cancellation, and lease-loss propagation to the active browser process.
7. Redacted structured audit events and security monitoring.
8. End-to-end tests for invalid certificates, expired/replayed commands, cross-tenant messages, stolen/revoked tokens, reconnect storms, oversized payloads, and cancellation.
9. Explicit user consent before enrolling a local browser device or starting a remote session.

## Current safety boundary

This bridge is a remote control transport for the existing read-only local relay, not a hosted browser fleet and not a general-purpose remote desktop. It does not bypass login, MFA, CAPTCHAs, anti-bot controls, paywalls, or website access controls. It must not be used to automate posting, messaging, bulk actions, account changes, or other write operations.

A passing unit test or successful WSS connection is not proof of production readiness. Public remote execution remains disabled until the control-plane, replay, device identity, cancellation, and sandbox gates in `docs/PRODUCTION_READINESS.md` pass.
