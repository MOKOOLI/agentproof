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

## 0.4 — Audit and operations
- [ ] Durable audit backend
- [ ] External checkpoints and export format
- [ ] Structured security events

## 0.5 — Developer experience
- [ ] CLI for policy validation and decision simulation
- [ ] Security test corpus and policy regression tests
- [ ] Documentation site
- [ ] External developer feedback

No feature is complete until it has tests, documentation, and a clearly stated security boundary.

## 0.6 — Hosted AgentProof platform (architecture defined; implementation planned)
- [x] Authenticated Marketplace API router prototype (injected identity resolver; publish, search, list, detail, download, consent, tenant installations)
- [ ] Hosted identity provider, tenant administration, developer console, and production control-plane hardening
- [x] Agent Marketplace: v1 manifests, ZIP package safety inspection, immutable SQLite and PostgreSQL artifact versions, authenticated publisher binding, permission-digest-bound tenant installation consent (PostgreSQL tenant-consent RLS migration included)
- [x] Embeddable read-only browser action runtime with per-action AgentProof authorization and exact-host egress guard
- [x] Optional browser runtime integration with durable tenant-scoped run events, action budgets, and per-run page-text limits
- [x] Typed read-only browser executor supports SQLite and PostgreSQL run stores; lifecycle, policy decisions, approval pauses, and cooperative cancellation
- [x] Authenticated tenant-scoped Browser Run Control API prototype (consent-pinned run creation, state, events, and cancellation)
- [x] Single-host SQLite run ledger with tenant scoping, sequenced events, lifecycle transitions, cancellation requests, and action/time budgets
- [x] PostgreSQL leased browser job queue with SKIP LOCKED claims, fenced leases, heartbeat, retries, and dead-letter recovery
- [x] Async lease-fenced worker consumer with heartbeat supervision, stale-lease cancellation, safe error classification, and opt-in retry classification
- [x] PostgreSQL browser control-plane migration with tenant-scoped runs, events, approvals, transactional outbox, and RLS policies
- [x] PostgreSQL run store with RLS tenant context, lifecycle transitions, event sequencing, cancellation, action budgets, and atomic run + event + outbox creation
- [x] PostgreSQL approval store with tenant context, idempotent requests, requester/approver separation, immutable decisions, and transactional audit events
- [x] Tenant-scoped transactional outbox dispatcher that atomically inserts queue references and marks outbox events delivered
- [x] Browser API router supports explicit PostgreSQL run/approval store injection (Marketplace registry remains SQLite)
- [x] Trusted executor composition boundary: authoritative tenant/run lookup, immutable pinned manifest digest, exact-version tenant consent, server-controlled plan loading, runtime identity binding (injected runtime isolation factory remains deployment-specific)
- [x] Manifest-bound browser policy ceiling: tenant policy can restrict but never expand the exact actions and hostnames declared by the pinned manifest; explicit tenant DENY remains authoritative
- [x] Durable PostgreSQL browser plan store with immutable plan digest, tenant RLS, run-creator binding, and exact manifest-digest verification in trusted executor
- [ ] Production executor adapter that composes PostgreSQL run/approval stores, policy reauthorization, and approval resume
- [x] Ephemeral per-run Playwright process/context factory with no persistent profile or cross-run storage reuse (runtime policy builder remains injected)
- [ ] Remote event streaming, durable cancellation propagation, worker capability routing, and hosted tenant/run orchestration
- [x] Durable tenant-scoped browser approval records, immutable decisions, request digests, and requester/approver separation (evidence only; no execution bypass)
- [x] Atomic durable browser pause checkpoint: exact step index, action, canonical hostname, plan digest, and manifest digest committed with the awaiting-approval transition
- [x] Fail-closed approval-resume design contract documenting exact plan/manifest/policy binding, one-time consumption, transactional outbox, lease fencing, and mandatory revalidation
- [x] PostgreSQL one-time approval consumption with immutable checkpoint revalidation and atomic resume-attempt/outbox creation (queue dispatch and execution remain disabled)
- [x] Bind approval records to tenant, requester, run, exact checkpoint step/action/resource, plan digest, manifest digest, and deterministic policy snapshot revision (SQLite schema upgrade + PostgreSQL migration 0004)
- [x] Atomically consume an approved PostgreSQL record once, revalidate its checkpoint digest, transition the run to queued, and write a unique resume-attempt + tenant-scoped resume-outbox record (migration 0005)
- [x] Add attempt-aware queue identity: one normal run job per tenant/run plus distinct idempotent resume jobs per tenant/resume-attempt (migration 0006)
- [x] Dispatch normal and approval-resume outbox rows atomically to distinct attempt-aware queue jobs (migration 0006; resume dispatch keyed by tenant + attempt ID)
- [x] Bind durable resume attempts to exact active queue leases with worker/token/expiry fencing; a new active queue token supersedes an old fence after retry/release (migration 0007; execution remains disabled)
- [x] Revalidate queue + attempt lease identity at action boundaries, including expiry checks (point-in-time check only; not atomic with browser side effects)
- [x] Derive a deterministic trusted resume cursor from the immutable plan, exact approval checkpoint, and ordered contiguous worker event history (pure validation primitive only; not executable)
- [x] Build an identity-bound resume instruction blueprint that excludes completed logical steps, separates context-only bootstrap from the approved action, and requires fresh authorization for every instruction (pure planner only; not executable)
- [x] Add a fresh per-instruction resume authorization gate: exact approved action may use matching REQUIRE_APPROVAL evidence; bootstrap and continuation require ordinary ALLOW; current DENY, stale policy revision, manifest mismatch, and identity mismatch fail closed (no browser side effects)
- [x] Add a single-instruction resume execution primitive to the policy-gated browser runtime: recheck active policy and run cancellation, validate exact page/URL hostname, require the consumed one-time grant for the approved step, enforce worker lease-owner binding, consume action budget, and record bounded step events (not yet a complete resume executor)
- [x] Derive, persist, and reload immutable PostgreSQL resume cursor evidence from the authoritative plan + ordered event history under the exact active queue lease; reject cancelled runs, stale leases, invalid digests, and cursor mutation (migration 0008; not executable)
- [x] Dedicated `TrustedBrowserResumeExecutor` claims attempt-bound jobs, derives/loads the authoritative cursor, verifies approval/manifest/consent/plan bindings, checks the exact lease before each instruction, and finalizes only under the active fence
- [x] Resume executor reauthorizes each supported read-only browser instruction against current manifest-bound tenant policy; the exact approved checkpoint consumes a one-time grant bound to the exact worker + lease token
- [x] Later continuation REQUIRE_APPROVAL atomically pauses the run, records a new checkpoint, and creates a fresh human approval request; resume attempt is finalized as paused (migration 0010); bootstrap still requires ordinary ALLOW
- [x] PostgreSQL Marketplace registry with immutable versions, artifact digest verification, tenant-consent RLS, and migration
- [x] Non-root Chromium worker image base and explicit disposable-sandbox deployment/security contract (not yet wired to per-job execution; no claim of OS/network isolation)
- [x] Document the browser egress gateway trust boundaries, fail-closed CONNECT/DNS/IP requirements, HTTPS limitations, and adversarial deployment acceptance tests (design contract only; no proxy implementation)
- [ ] Per-job container/VM launcher, enforced default-deny egress proxy/firewall, hard timeout/kill supervision, and deployment-level adversarial sandbox tests
- [ ] Hosted API composition, deployment-managed least-privilege migrations/RLS roles, artifact retention, metering, quotas, and live event streaming
- [ ] Marketplace evaluations, moderation, creator analytics, and billing

See `docs/PLATFORM_ARCHITECTURE.md` for the product boundary, security baseline, API outline, run lifecycle, and acceptance criteria.

- [x] Add an atomic PostgreSQL `finish_attempt` transition: exact live resume lease + claimed attempt + queued/running run are locked together; pre-start failures and post-start completion/failure/cancellation are finalized atomically with audit events, and stale workers cannot finalize.

- [x] Add `TrustedBrowserResumeExecutor` composition and unit coverage for approved-step execution, one-time grant consumption, preflight failure finalization, and browser-action failure finalization; production service wiring, PostgreSQL end-to-end executor validation, authenticated approval/resume API, and hosted sandbox deployment remain open.


## Release gate

The consolidated deployment blockers and evidence required for local preview, private staging, private beta, and public release are tracked in [Production Readiness](docs/PRODUCTION_READINESS.md). The hosted browser service remains NO-GO for public execution until the blocking isolation and control-plane gates are verified.
