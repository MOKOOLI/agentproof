# Local browser worker orchestration

**Status:** read-only execution and durable approval-resume primitives exist. The PostgreSQL queue consumer, outbox dispatcher, trusted normal executor, and dedicated trusted resume executor are implemented as composable components with tests. They are **not yet wired into a hosted service** and do not constitute a production browser fleet.

## Execution model

The local BrowserWorker coordinates a run store implementing the worker protocol (SQLite or PostgreSQL), a PolicyGatedBrowserRuntime, and a typed read-only plan.

Supported steps:
- BrowserStep("navigate", "https://allowed.example/path")
- BrowserStep("read_page")

The first step must navigate. Plans are limited to 100 steps. Clicks, form submission, posting, messaging, arbitrary JavaScript, and account changes are not represented in the read-only step model.

## Implemented control-plane primitives

- Authenticated tenant-scoped run creation, history, state, events, and cancellation request APIs.
- Manifest-digest-pinned installation consent.
- SQLite and PostgreSQL run stores with ordered events and action/time budgets.
- PostgreSQL leased queue, transactional outbox dispatcher, heartbeat, retries, and dead-letter recovery.
- Authenticated approval records bound to run, requester, exact checkpoint, plan digest, manifest digest, and policy revision.
- Atomic one-time approval consumption and attempt-aware resume queue scheduling.
- Lease-fenced resume attempts and immutable resume cursor evidence.
- Dedicated TrustedBrowserResumeExecutor with authoritative plan/manifest/consent checks, per-instruction policy re-authorization, one-time grant consumption, and fenced finalization.
- A later continuation that requires approval pauses and creates a new approval checkpoint rather than running without approval.

## Lifecycle

1. A trusted host authenticates the user and resolves the tenant.
2. The tenant installs an immutable Marketplace manifest version and grants consent to its exact digest.
3. A run is created through the authenticated Browser Run API with bounded action, duration, and page-text budgets.
4. A trusted planner/host supplies an immutable server-side plan; browser request data is never treated as an execution plan.
5. The trusted executor evaluates AgentProof policy before each supported browser instruction.
6. A deny fails closed. A require-approval decision pauses execution and persists a checkpoint.
7. An authorized human decision is bound to the exact checkpoint. Resume scheduling consumes the approved record once and writes an attempt-aware outbox item.
8. The dedicated resume executor claims the exact attempt under a live worker lease, reloads authoritative state, revalidates identity/consent/manifest/plan/policy, and consumes a one-time execution grant for the approved instruction.
9. Every continuation instruction is independently authorized. A new approval requirement pauses again.
10. Events and final state remain tenant-scoped.

## Remaining integration and deployment work

- The host application must compose PostgreSQL run, approval, resume, plan, registry, and queue stores with the dispatcher and both trusted executors.
- A trusted tenant provider, worker identity, authentication, policy factory, and runtime isolation factory must be supplied by deployment configuration.
- The queue consumer is not itself a per-job container/VM launcher.
- The current Playwright factory provides a fresh process/context but does not create an OS security boundary.
- The browser sandbox image is only a non-root image base. It must be launched with per-job resource limits, read-only root filesystem, dropped capabilities, seccomp, no host mounts, and guaranteed cleanup.
- Network egress must be enforced outside the browser process by a default-deny firewall/CNI and a reviewed egress gateway. Playwright routing alone is not isolation.
- Remote event streaming, durable cancellation propagation into active browser processes, artifact storage/redaction, quotas, metering, and hosted tenant orchestration remain unimplemented.
- PostgreSQL end-to-end validation of the full trusted executor composition and adversarial deployment tests remain required.

## Safety boundary

The current browser step model is read-only. Do not add form submission, posting, messaging, arbitrary JavaScript, credential changes, or other side effects to the general executor. Any future write workflow must use a separate typed action model, fresh policy evaluation, authenticated action-bound human approval, one-time grants, and end-to-end tests. Approval must never override explicit policy DENY.

See Distributed Worker, Approval Resume Protocol, Browser Egress Gateway, and Production Readiness.
