# Production readiness and release gates

**Current decision: NO-GO for public hosted browser execution.** The repository contains substantial authorization, browser, queue, marketplace, and approval/resume primitives. A library component or passing unit test is not proof that the complete hosted system is secure or operational.

This checklist is an acceptance contract. Mark an item complete only after implementation, automated tests, deployment evidence, and an owner-reviewed result exist. Do not weaken a gate to make a release appear ready.

## Gate 1 — Trusted control plane

- [ ] Production identity provider configuration and deployment verification (generic OIDC token-verification adapter is implemented; no provider is configured or production-verified).
- [x] PostgreSQL membership repository with server-derived roles/publisher/tenant, immediate revocation lookup, and ambiguous-membership fail-closed behavior (migration 0013; not yet provisioned in a deployed control plane).
- [ ] Server-derived user, tenant, publisher, and worker identities; no client-supplied tenant authority in a deployed API composition (OIDC composition and creator/tenant-admin run authorization tests exist; production deployment is not verified).
- [ ] Authenticated tenant administration UI/API, account recovery, and operational provisioning workflow (repository lifecycle primitives exist; no public provisioning endpoint).
- [ ] Least-privilege PostgreSQL roles; runtime roles must not have BYPASSRLS. Separate API, worker, Marketplace API/worker, and OIDC DSNs plus API-only/worker-only process factories are implemented; production grants and actual credential tests remain outstanding (see docs/MARKETPLACE_DATABASE_ROLES.md).
- [ ] Deployment-managed, ordered migrations and rollback/recovery procedure.
- [ ] Secret vault/KMS integration, rotation, revocation, and no secrets in prompts/logs/artifacts.
- [ ] Abuse controls and emergency kill switch. Tenant/user-scoped idempotency and fixed-window rate limits for browser API mutations are implemented and tested. Durable worker pause, monotonic epoch fencing, active-executor cancellation at the next heartbeat, and a private platform-admin router are implemented and integration-tested; private management-service deployment, production grants/monitoring, supervisor termination evidence, and measured incident-response latency remain outstanding.

## Gate 2 — Trusted execution composition

- [ ] One explicit production composition root wires registry, PostgreSQL API/worker run/approval/plan/resume stores, queue, outbox dispatcher, trusted executors, policy builder, and identity provider (API-only and worker-only factories plus a signal-aware worker entry point exist; deployed runtime policy builder, role grants, and process/deployment evidence remain outstanding).
- [ ] Normal run jobs and approval-resume jobs route only to their corresponding trusted executor.
- [ ] Tenant enumeration and worker capability routing come from trusted server configuration.
- [ ] PostgreSQL end-to-end tests cover atomic run+plan+outbox creation, completion, approval, resume, repeated resume, cancellation, retry, and worker crash (atomic creation/plan gating is tested; full lifecycle E2E remains outstanding).
- [ ] Policy is re-evaluated immediately before each instruction; explicit DENY always wins.
- [ ] No queue payload, browser page, LLM output, or Marketplace package can supply an authoritative plan or identity. The authenticated user may submit only a declarative plan that is validated, manifest-bound, and rechecked by the trusted executor.

## Gate 3 — OS and network isolation (blocking)

- [ ] Per-job disposable container or VM launcher; one tenant/run per sandbox.
- [ ] Non-root UID, read-only root filesystem, dropped Linux capabilities, no-new-privileges, reviewed seccomp, bounded tmpfs.
- [ ] No host filesystem, Docker socket, host PID/network namespace, devices, database credentials, or cloud metadata access.
- [ ] Hard CPU, memory, PID, file-descriptor, download-size, action, connection, and wall-clock limits.
- [ ] Forced process/container termination and guaranteed cleanup on timeout, cancellation, lease loss, or worker shutdown.
- [ ] Host/CNI firewall enforces default-deny egress; browser has no direct DNS, UDP/QUIC, or direct TCP route.
- [ ] Egress gateway authenticates short-lived per-run capabilities, resolves DNS itself, rejects prohibited IP classes, pins the selected IP, and revalidates every connection.
- [ ] Gateway capability expiry, cancellation, lease loss, and policy revocation close active tunnels.
- [ ] Adversarial tests run from inside the actual deployed sandbox network namespace, including SSRF, IPv6, DNS rebinding, redirects, metadata, and direct-egress attempts.
- [ ] No production browser workload can reach control-plane, queue, database, or cloud metadata networks.

## Gate 4 — Browser behavior and data handling

- [ ] Read-only MVP scope is explicit and enforced; no arbitrary JavaScript or unapproved write actions.
- [ ] Page content, DOM, downloads, and Marketplace metadata are always treated as untrusted data (prompt-injection boundary).
- [ ] Cookies, authorization headers, credentials, query strings, personal data, and sensitive page text are redacted from logs, traces, screenshots, and artifacts.
- [ ] Download scanning, size limits, MIME validation, retention, deletion, and access control.
- [ ] Browser process crash, navigation timeout, stuck renderer, and unexpected popup recovery tests.
- [ ] Session and temporary filesystem cleanup verified after success, failure, cancellation, and worker crash.
- [ ] Website access respects authentication, authorization, and applicable terms; no CAPTCHA, anti-bot, paywall, or access-control bypass.

## Gate 5 — Live operations and user experience

- [ ] Hosted run API composition with authenticated worker control (API-only and worker-only composition factories and the worker CLI exist; production deployment and runtime evidence remain outstanding).
- [ ] SSE/WebSocket event stream with replay cursor, tenant authorization, and bounded retention.
- [ ] Cancellation propagates to the active browser process and network tunnel within a measured deadline.
- [ ] User-facing run creation, progress, approval, cancellation, result, and history interface (the API supports declarative read-only plan submission; the integrated dashboard is not yet present).
- [ ] Structured result schema and artifact retrieval with short-lived authorized URLs.
- [ ] Per-tenant quotas, concurrency limits, usage metering, budget enforcement, and billing reconciliation.
- [ ] Structured logs, metrics, traces, alerting, on-call runbooks, and incident response (worker entry point handles SIGINT/SIGTERM; deployment supervisor, browser cleanup, and operational runbooks remain outstanding).
- [ ] Backups, restore drills, retention/deletion workflow, and disaster recovery objectives.

## Gate 6 — Marketplace supply chain

- [ ] Publisher verification and secure account recovery.
- [ ] Immutable package digest and manifest verification at install and execution time.
- [ ] Dependency allowlist, malware/static inspection, sandboxed evaluation, and permission-diff review.
- [ ] No Marketplace package code executes in the control plane or shared worker process.
- [ ] Moderation, abuse reports, revocation, quarantine, and security response process.
- [ ] Ratings only from verified executions; no unsupported safety certification claims.

## Gate 7 — Release validation

- [ ] CI passes on supported Python versions, lint, type checking, package build, migration checks, and browser image build.
- [ ] PostgreSQL integration suite runs against the same major version intended for production.
- [ ] Full end-to-end suite passes against a disposable deployment.
- [ ] Tenant isolation, approval replay, stale lease, prompt injection, SSRF, DNS rebinding, and failure-recovery suites pass.
- [ ] Load tests establish throughput, p50/p95 latency, memory per run, queue delay, and cost per successful run.
- [ ] Independent security review of threat model, deployment manifests, firewall rules, and secrets handling.
- [ ] Rollback, kill switch, and restore procedures exercised.
- [ ] Public beta approval is based on recorded evidence, not a checklist assertion.

## Release stages

1. **Local developer preview:** permitted with test accounts and non-sensitive data.
2. **Private staging:** only after Gates 1–4 have staging evidence; use isolated test tenants and approved target sites.
3. **Private beta:** only after Gates 1–7 are reviewed; restrict users, domains, concurrency, and task types.
4. **Public release:** only after independent security review, incident procedures, support, privacy/retention terms, and capacity validation.

## Explicit non-goals for the first release

- Universal compatibility with every website.
- CAPTCHA, anti-bot, paywall, or access-control bypass.
- Unattended payments, destructive account/cloud actions, or bulk messaging.
- Arbitrary third-party package execution in the control plane.
- Treating a unit test, container image build, or application-level URL allowlist as proof of sandbox isolation.
