# Roadmap

This roadmap describes intended work, not completed functionality.

## 0.1 — Authorization core
- [x] Typed action, principal, and decision models
- [x] Deterministic policy matching
- [x] Default-deny behavior and deny-overrides
- [x] In-process hash-chained audit events
- [x] CI validation on Python 3.11, Python 3.12, and Python 3.13

## 0.2 — Approval primitives and enforcement
- [x] Canonical action digest bound to identity, action, context, request, and policy version
- [x] Expiring, single-use approval tokens
- [x] Framework-neutral fail-closed execution guard
- [x] MCP server demo and OAuth resource-server integration
- [x] SQLite durable store with transactional single-use consumption on one host
- [x] Authenticated approver integration hooks with fail-closed identity and action authorization callbacks
- [x] Signed, portable approval receipts (Ed25519; issuer/key ID, canonical payload, verifier and key-rotation registry support)
- [x] PostgreSQL store for multi-host deployments (optional psycopg 3 adapter with transactional row locking and CI integration tests)
- [ ] Approval UI and SSO/MFA integration examples

## 0.3 — Policy safety and integration layer
- [x] Side-effect-free policy comparison against caller-supplied action corpus
- [ ] Versioned policy corpus and CI regression gates
- [ ] MCP integration for existing servers beyond the standalone example
- [ ] OPA integration
- [ ] Re-authorize against current policy immediately before execution
- [x] Structured execution outcome evidence record with explicit host trust boundary

## 0.4 — Audit and operations
- [ ] Durable audit backend
- [ ] External checkpoints and export format
- [x] Structured execution evidence schema (caller-emitted; not remote attestation)
- [ ] Durable signed execution evidence and independently managed audit persistence
- [ ] Structured security events

## 0.5 — Developer experience
- [ ] CLI for policy validation and decision simulation
- [ ] Security test corpus and policy regression tests
- [ ] Documentation site
- [ ] External developer feedback

No feature is complete until it has tests, documentation, and a clearly stated security boundary.

## 0.6 — Hosted AgentProof platform (architecture defined; implementation planned)
- [x] Authenticated Marketplace API router prototype (injected identity resolver; publish, search, list, detail, download, consent, tenant installations)
- [x] Generic OIDC JWT verification adapter with fixed issuer/audience, pinned JWKS URL, short token lifetime, and server-side membership callback
- [x] PostgreSQL-backed OIDC subject-to-tenant membership repository with trusted role/publisher resolution, revocation, explicit reactivation, and fail-closed ambiguous tenant handling (migration 0013; DB grants remain deployment-managed)
- [x] OIDC platform composition factory wiring the verifier and membership directory into Marketplace and Browser APIs, with API-level tenant/role/revocation integration tests (not deployment-verified)
- [ ] Hosted identity provider configuration, authenticated tenant administration, developer console, and production control-plane hardening
- [x] Agent Marketplace: v1 manifests, safe ZIP inspection, immutable SQLite/PostgreSQL artifact versions, authenticated publisher binding, and permission-digest-bound tenant consent
- [x] Read-only browser runtime with per-action AgentProof authorization and exact-host egress guard
- [x] Tenant-scoped run events, action budgets, page-text limits, lifecycle, approval pauses, and cooperative cancellation
- [x] Authenticated tenant-scoped Browser Run Control API prototype
- [x] Creator/tenant-admin run authorization, immutable plan retrieval, atomic run+plan+outbox creation, and plan-gated dispatch
- [x] Tenant/user-scoped 24-hour Idempotency-Key replay protection for hosted run creation
- [x] Separate API-only and worker-only process factories with a signal-aware worker entry point (deployment runtime and external supervision remain outstanding)
- [x] PostgreSQL leased browser queue with SKIP LOCKED, fenced leases, heartbeat, retries, and dead-letter recovery
- [x] PostgreSQL run, approval, plan, registry, and resume stores with tenant RLS and ordered migrations
- [x] Tenant-scoped transactional outbox and attempt-aware normal/resume queue dispatch
- [x] Trusted browser executor and dedicated approval-resume executor with manifest/consent/plan binding and per-instruction authorization
- [x] One-time approval consumption, immutable pause checkpoints, lease-fenced resume attempts, and continuation re-approval
- [x] Non-root Chromium worker image base and disposable-sandbox deployment/security contract (not yet wired to per-job execution)
- [x] Browser egress gateway policy primitives, pinned-IP TLS connector, signed short-lived capabilities, and durable PostgreSQL nonce-consumption primitive
- [x] Secure outbound WSS remote bridge client prototype: HMAC-signed tenant/run-bound commands, expiry and replay checks, size limits, reconnect loop, and read-only relay dispatch
- [ ] Durable shared replay store and hosted bridge server/device enrollment/key rotation
- [ ] End-to-end remote bridge tests against a deployed WSS service, including revocation and cancellation propagation
- [ ] Per-job container/VM launcher, enforced default-deny egress proxy/firewall, hard timeout/kill supervision, and deployment-level adversarial sandbox tests
- [ ] Production executor adapter, hosted API composition, least-privilege migration roles, artifact retention, metering, quotas, and live event streaming
- [ ] Marketplace evaluations, moderation, creator analytics, and billing

See [Platform Architecture](docs/PLATFORM_ARCHITECTURE.md), [Remote Bridge](docs/REMOTE_BRIDGE.md), [Tenant Memberships](docs/TENANT_MEMBERSHIPS.md), [OIDC Platform Composition](docs/OIDC_PLATFORM_COMPOSITION.md), [Marketplace Database Roles](docs/MARKETPLACE_DATABASE_ROLES.md),  [Browser API](docs/BROWSER_API.md), [Worker Deployment](docs/WORKER_DEPLOYMENT.md), and [Production Readiness](docs/PRODUCTION_READINESS.md).

## Release gate

The hosted browser service remains NO-GO for public execution until the control-plane, replay, device identity, cancellation, and sandbox gates in docs/PRODUCTION_READINESS.md are verified.
