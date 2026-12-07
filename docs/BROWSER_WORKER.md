# Local browser worker orchestration

**Status:** typed read-only execution primitive now supports SQLite and PostgreSQL run stores. The separate lease-fenced queue consumer is documented in [DISTRIBUTED_WORKER.md](DISTRIBUTED_WORKER.md); neither component alone is a hosted browser service.

## Execution model

`BrowserWorker` coordinates a run store implementing the worker protocol (SQLite or PostgreSQL), a `PolicyGatedBrowserRuntime`, and a typed read-only plan.

Supported steps:
- `BrowserStep("navigate", "https://allowed.example/path")`
- `BrowserStep("read_page")`

The first step must navigate. Plans are limited to 100 steps. Clicks, form submission, posting, messaging, arbitrary JavaScript, and account changes are not represented in the step model.

## Lifecycle

1. A tenant creates a run through the authenticated Browser Run API. The API requires consent for the exact immutable Marketplace manifest digest.
2. The worker accepts only a queued run and transitions it to running.
3. Before each browser action, the runtime evaluates AgentProof policy and atomically consumes the run action budget only for an allowed action.
4. Policy decisions, action-budget consumption, navigation summaries, and bounded read summaries are recorded as tenant-scoped events. Page text and URL query strings are not persisted.
5. A deny transitions the run to failed. A require-approval decision pauses it in `awaiting_approval`; no browser action executes.
6. The pause and its `worker.approval_required` checkpoint event commit atomically. In the trusted executor path, the checkpoint records the step index, action, canonical hostname, immutable plan digest, pinned manifest digest, and deterministic SHA-256 policy snapshot revision.
7. Cancellation is checked between steps and before each action budget is consumed.
8. Successful completion transitions the run to succeeded.

## Important limits

- Durable approval evidence is available through `SQLiteBrowserApprovalStore` and the authenticated Browser API. Decisions are tenant-scoped, digest-bound, immutable, limited to trusted tenant admins, and cannot be self-approved.
- Atomic pause checkpoints now persist the exact step, action, canonical hostname, plan digest, and manifest digest together with the `awaiting_approval` transition. The approval record itself is not yet cryptographically bound to all of those fields.
- Approval resume is **not** implemented. The fail-closed design contract is documented in [APPROVAL_RESUME_PROTOCOL.md](APPROVAL_RESUME_PROTOCOL.md); do not automatically requeue approved runs until full approval binding (including policy revision), one-time consumption, resume outbox scheduling, and executor revalidation are implemented and integration-tested.
- Each Playwright navigation/read timeout is capped by the remaining run deadline. Cancellation remains cooperative; a currently running browser operation is not forcefully interrupted before its bounded timeout.
- The worker receives an already-created browser page. Browser process isolation, worker scheduling, and remote access are separate components still required for hosted deployment.
- PostgreSQL run-store support is covered by an integration test, but the queue consumer is not yet composed with this execution primitive. The current worker does not yet load a trusted plan from Marketplace artifacts or construct an isolated browser context.
