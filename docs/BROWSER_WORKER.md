# Local browser worker orchestration

**Status:** bounded in-process worker prototype; it is not a distributed queue or hosted browser service.

## Execution model

`BrowserWorker` coordinates a single `SQLiteBrowserRunStore`, a `PolicyGatedBrowserRuntime`, and a typed read-only plan.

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
6. Cancellation is checked between steps and before each action budget is consumed.
7. Successful completion transitions the run to succeeded.

## Important limits

- Approval pause/resume is not yet implemented. A run paused for approval remains paused until a future authenticated approval workflow is connected.
- Each Playwright navigation/read timeout is capped by the remaining run deadline. Cancellation remains cooperative; a currently running browser operation is not forcefully interrupted before its bounded timeout.
- The worker receives an already-created browser page. Browser process isolation, worker scheduling, and remote access are separate components still required for hosted deployment.
- The current worker and SQLite ledger are intended for local/single-host development only.
