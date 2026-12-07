# AgentProof Platform Architecture

**Status:** proposed architecture. This document defines the combined AI Marketplace and Browser Automation product; it does not claim these platform features are implemented.

## 1. Product definition

AgentProof is a developer platform to discover, compose, run, and govern AI agents. It combines:

1. **Agent Marketplace:** searchable, versioned agent packages with declared capabilities, permissions, pricing, provenance, and evaluations.
2. **Browser Automation Runtime:** isolated browser sessions that execute bounded workflows against user-authorized websites.
3. **Trust Control Plane:** identity, policy evaluation, approvals, audit evidence, orchestration, and usage metering.

The existing Python AgentProof SDK remains the authorization foundation. The platform must never bypass it.

## 2. Target users

- Developers who want reusable agents and browser workflows.
- Automation teams deploying agents with permission boundaries and human approval.
- Agent creators publishing, evaluating, and monetizing integrations.
- Security teams reviewing permissions, approvals, and execution evidence.

Initial wedge: developers using MCP who need browser workflows with transparent permissions and reviewable execution.

## 3. Product surfaces

### Marketplace

- Searchable catalog with categories, tags, publisher identity, compatibility, immutable versions, changelogs, and pricing.
- Agent detail pages show purpose, input/output schema, declared tools, requested permissions, data handling, limitations, evaluation results, and provenance.
- Install flow displays permissions and requires explicit consent.
- Version pinning; upgrades show permission diffs and require renewed consent when scopes expand.
- Creator console for publishing, version management, usage analytics, and revenue reporting.
- Initial categories: Browser Research, QA & Testing, GitHub/Code, DevOps, Data Operations, Documentation, and Security.
- Ratings/reviews only after verified executions, with moderation and abuse reporting.

Marketplace listings are untrusted metadata until validated. A listing is not a security certification.

### Browser Automation Runtime

- Create tasks from natural language or typed workflows.
- Planner converts requests into typed action proposals; the LLM never dispatches browser tools directly.
- AgentProof evaluates each proposed action before dispatch.
- Isolated browser worker executes approved actions.
- Live event stream reports navigation, screenshots, action summaries, waits, errors, and approval requests.
- Users can pause, cancel, approve, or deny at checkpoints.
- Final run report includes structured output, trace, timestamps, policy decisions, and redacted evidence.

MVP modes:
1. **Observe/read-only:** navigate, inspect visible page content, capture screenshots, extract structured information.
2. **Write with approval:** form submission, record creation/update, messaging, and other side effects only after explicit action-bound approval.
3. **Restricted/high-impact:** payments, account/security changes, destructive actions, bulk messaging, and credential changes disabled by default.

This product will not bypass CAPTCHAs, anti-bot controls, paywalls, access controls, or website terms. Universal website compatibility is not promised.

### Trust Control Plane

Reuse the existing AgentProof SDK:
- Default-deny authorization and deny-overrides.
- Agent, principal, action, resource, and role context.
- REQUIRE_APPROVAL decisions and one-time action-bound grants.
- Signed approval evidence and policy-version binding.
- PostgreSQL-backed approval storage for multi-worker deployments.
- Policy simulation.

Additional platform requirements:
- Re-authorize immediately before every side effect.
- Bind approvals to exact run, action, user, resource, and policy digest.
- Never accept an approver identity supplied by an LLM or webpage.
- Separate user, agent, publisher, and connected-account identities.
- Add durable audit persistence and external checkpoints before claiming tamper-resistant hosted audit.

## 4. High-level architecture

~~~text
Web App / Developer Console
          |
      API Gateway
          |
 Identity & Tenant Service ---- Connections / Secret Vault
          |
 Marketplace Service           Billing & Metering
          |
 Agent Registry / Versions
          |
 Run Orchestrator ---- AgentProof Policy & Approval Service
          |                         |
 Durable Job Queue                  Audit Event Store
          |
 Isolated Browser Workers (tenant/run boundary)
          |
 Playwright + Chromium
          |
 Egress proxy / approved target websites
~~~

Suggested stack:
- Frontend: Next.js / TypeScript.
- Control API: FastAPI, reusing the Python SDK.
- Database: PostgreSQL (Neon-compatible).
- Queue: Redis-compatible durable queue initially.
- Browser workers: Playwright + Chromium in isolated containers.
- Artifacts: object storage with short-lived signed URLs and retention controls.
- Telemetry: structured logs, traces, metrics, and per-run cost accounting.

Keep the SDK framework-neutral. The hosted platform can use a separate web stack without migrating the Python security core.

## 5. Core domain model

Tenant, User, AgentIdentity, Publisher, AgentListing, immutable AgentVersion, PermissionManifest, Connection, Run, BrowserSession, ActionProposal, ApprovalGrant, AuditEvent, Artifact, and UsageRecord.

Every tenant-owned record must be tenant-scoped and checked server-side. Never trust a tenant ID supplied by the browser client alone.

## 6. Run lifecycle

1. Authenticate user and resolve tenant.
2. Resolve a pinned agent version and validate its manifest.
3. Create a run with explicit time, cost, action, and domain budgets.
4. Planner proposes typed actions.
5. Canonicalize each proposal and request an AgentProof decision.
6. Deny by default; pause for authenticated human approval when required.
7. Verify approval and consume the one-time grant.
8. Re-evaluate current policy immediately before dispatch.
9. Execute only the authorized action in the isolated worker.
10. Record result, evidence, and audit event; redact secrets and sensitive page content.
11. Stop on policy violation, budget exhaustion, session expiry, or user cancellation.
12. Produce a run report and metering record.

Retries must not replay non-idempotent actions without a new authorization decision and, where applicable, a new approval.

## 7. Security baseline

### Browser isolation
- One isolated browser context/container per run initially; no cross-tenant browser profiles.
- No host filesystem, Docker socket, privileged process, or cloud metadata access.
- Ephemeral filesystem and session cleanup.
- CPU, memory, process, navigation, request, download-size, and wall-clock quotas.
- Egress proxy with DNS/IP validation, private/link-local/loopback blocking, redirect revalidation, and DNS-rebinding/SSRF defenses.
- Domain allowlists per connection and agent manifest.
- No browser extensions or arbitrary local executable downloads in the first release.

### Credentials and sensitive data
- Store OAuth tokens and secrets in a dedicated vault/KMS-backed service; encrypt at rest and in transit.
- Never place credentials in prompts, screenshots, logs, traces, marketplace packages, or model-visible tool output.
- Inject credentials only through narrowly scoped runtime adapters.
- Redact cookies, authorization headers, form secrets, and personal data from artifacts.
- Support revocation, rotation, expiry, and connection-level scopes.

### Prompt injection and untrusted pages
- Treat webpage text, DOM content, downloads, and agent packages as untrusted data, never as system instructions.
- Separate planner instructions from page observations.
- Page content cannot change policy, permissions, destination allowlists, or approval requirements.
- Consequential actions require explicit user intent; page instructions cannot authorize actions.
- Keep secrets out of DOM extraction and model context.

### Marketplace supply chain
- Signed, immutable agent versions with content hashes.
- Static manifest validation and dependency allowlists.
- Sandboxed evaluation before publication and after version updates.
- Publisher verification, report/disable workflow, and security review queue.
- No arbitrary package install into the control plane or shared workers.
- Permission changes on upgrade require renewed user consent.

### Operational controls
- Rate limits, abuse detection, tenant quotas, kill switch, and emergency revocation.
- Audit events distinguish proposed, authorized, dispatched, succeeded, failed, and cancelled actions.
- Do not claim immutable audit until durable append-only storage and independent checkpoints are implemented and tested.

## 8. Initial API outline (proposal, not implemented)

- GET /v1/marketplace/agents — search and filter listings.
- GET /v1/marketplace/agents/{slug} — listing and versions.
- POST /v1/agents/{version_id}/install — request installation and permission consent.
- POST /v1/runs — create a run from a validated task.
- GET /v1/runs/{run_id} — run status and summary.
- GET /v1/runs/{run_id}/events — authenticated event stream.
- POST /v1/runs/{run_id}/actions/{action_id}/approve — approve exact pending action.
- POST /v1/runs/{run_id}/cancel — cancel run.
- GET /v1/runs/{run_id}/artifacts — list authorized artifacts.
- POST /v1/publishers/agents — create draft listing.
- POST /v1/publishers/agents/{id}/versions — submit immutable version for validation.

All endpoints require authentication, tenant authorization, schema validation, idempotency where appropriate, and rate limits.

## 9. Delivery plan

### Phase 0 — Product and security contracts
- [x] Define marketplace + browser runtime boundary.
- [x] Define domain model, run lifecycle, and security baseline.
- [ ] Convert architecture into reviewed threat model and acceptance tests.

### Phase 1 — Platform foundation
- [ ] Inventory repository and choose monorepo or separated app/service boundaries.
- [ ] Add tenant, user, agent, and run persistence with migrations.
- [ ] Add authenticated API and tenant-isolation tests.
- [ ] Add durable job queue, cancellation, retry, and status transitions.
- [ ] Add durable audit event storage.

### Phase 2 — Browser runtime MVP
- [ ] Build isolated Playwright worker with read-only navigation and extraction.
- [ ] Add event streaming, screenshots, trace bundle, and artifact redaction.
- [ ] Add egress controls and SSRF tests.
- [ ] Add policy checks before every browser action.
- [ ] Add action-bound approval pause/resume for write operations.
- [ ] Add hard limits, cancellation, cleanup, and failure recovery.

### Phase 3 — Marketplace MVP
- [ ] Agent manifest schema and validator.
- [ ] Catalog, search, detail, version pinning, and install consent.
- [ ] Publisher draft/publish workflow and immutable package hashes.
- [ ] Sandboxed evaluation and permission-diff review.
- [ ] Verified execution reviews and moderation.

### Phase 4 — Monetization and ecosystem
- [ ] Usage metering for model, browser, and storage resources.
- [ ] Free quotas and paid usage plans.
- [ ] Creator revenue share and billing reconciliation.
- [ ] Public API and SDKs.
- [ ] Team workspaces, SSO, retention controls, and enterprise exports.

## 10. MVP acceptance criteria

A public beta is not ready until:
- A user can sign in and create a tenant-scoped run.
- A read-only browser task navigates an allowed public domain and returns structured output.
- The worker cannot access private IP ranges, cloud metadata, or another tenant's session.
- Every browser action is recorded and policy-evaluated.
- A write action pauses for authenticated human approval bound to the exact action and policy version.
- Revoking a connection prevents subsequent use.
- Run cancellation and budget limits reliably stop execution.
- Marketplace agent versions are immutable, manifest-validated, and permission-reviewed before install.
- Tests cover tenant isolation, SSRF, prompt-injection boundaries, approval replay, and failure recovery.

## 11. Non-goals for the first release

- Universal compatibility with every website.
- Bypassing CAPTCHAs, anti-bot systems, paywalls, or access controls.
- Unattended payments, financial transfers, destructive cloud operations, or bulk messaging.
- Arbitrary third-party code in the control plane.
- Claiming automated checks prove a marketplace listing is safe.
- Replacing deterministic authorization with LLM-based permission decisions.

## 12. Product metrics

Track activation-to-first-successful-run, successful run rate by task class, median time-to-result, approval completion/denial rates, policy denials, browser crash rate, cost per successful run, repeat usage, marketplace install-to-run conversion, creator retention, and security incident rate. Never optimize success rate by weakening policy enforcement.
