# Approval Resume Protocol (design contract)

**Status: a lease-fenced trusted resume executor is now implemented on top of atomic approval consumption, durable resume-outbox dispatch, immutable cursor/plan validation, fresh per-instruction policy checks, one-time execution grants, and isolated browser contexts. It is not yet automatically wired into a production worker deployment; approval renewal for later steps and an authenticated resume API remain disabled.** The current implementation creates a one-time resume attempt and returns the run to queued in the same transaction as the outbox event. The dispatcher can create a distinct resume job, but the normal trusted executor rejects that job kind until a dedicated resume-aware executor is complete.

## Security invariant

An approval is not a general permission and must never turn a policy denial into an allow. It is a one-time, narrowly scoped human attestation for one exact pending action in one exact immutable run plan. At resume time, the current tenant policy and pinned manifest permission ceiling must independently permit the action or explicitly classify it as eligible for human approval.

## Approval binding

Before a resume implementation is enabled, each approval request must bind all of the following in a canonical SHA-256 digest:

- tenant ID and run ID
- requesting user ID and step index
- exact action identifier and canonical resource
- immutable browser plan digest
- pinned Marketplace slug, version, publisher ID, and manifest digest
- policy revision or policy snapshot identifier used when the approval was requested

The approval record must be immutable after its single decision. Repeated decision requests must fail closed; duplicate request creation must return the same pending record only when every bound field is identical.

## Required state machine

1. `RUNNING`: worker evaluates the next step.
2. `AWAITING_APPROVAL`: policy returns `REQUIRE_APPROVAL`; the worker atomically records the exact step index, action, canonical hostname, plan digest, manifest digest, and deterministic policy snapshot revision with the state transition. The action is not executed. The approval store derives these values from that checkpoint and binds them into the request digest.
3. `APPROVED`: a different authenticated tenant administrator records a one-time decision against the exact request digest. This is evidence only.
4. `RESUME_QUEUED`: the PostgreSQL resume store locks the approval and run, verifies the stored checkpoint and digest, inserts a unique resume-attempt row, changes the run to `queued`, and inserts a tenant-scoped resume-outbox row in one transaction. Duplicate consumption returns the same attempt; it does not create another one.
5. `RUNNING` (not yet enabled): a future queue dispatcher and trusted worker must validate the resume attempt before opening a fresh isolated browser context.

A denied, cancelled, expired, malformed, mismatched, already-consumed, or stale approval must never produce a resume job.

## Mandatory revalidation before the approved step

The trusted executor must reload and verify, in this order:

1. The authoritative run is queued for this specific resume attempt and is not cancelled or expired.
2. The approval decision is approved, belongs to the same tenant/run, is decided by a different user, and has not been consumed.
3. The approval digest matches the exact step and canonical resource in the currently stored immutable plan.
4. The current plan digest and pinned manifest digest are byte-for-byte identical to the approved values.
5. The tenant still has installation consent for the exact immutable manifest version and digest.
6. The current tenant policy is loaded. A current explicit `DENY` always wins. The manifest permission ceiling must still contain the exact action and hostname.
7. The action budget and remaining run deadline are still valid.
8. Only the approved step may receive the one-time approval evidence. All later steps must undergo ordinary policy evaluation.

If the policy revision changed since the approval request, the implementation must re-evaluate against the new policy. A new deny blocks execution; a new approval requirement requires a new human decision. An approval must never override an explicit deny or expand manifest permissions.

## Queue and idempotency requirements

- Resume scheduling must use a transactional outbox in the same database transaction as approval consumption and run-state transition.
- The queue message carries only tenant/run/resume-attempt references, never browser plans, credentials, cookies, or page contents.
- Queue delivery is at-least-once. A unique resume-attempt ID and a database uniqueness constraint must make processing idempotent.
- A stale worker lease must be fenced from acknowledging, failing, or changing the state of a newer attempt.
- A fresh policy decision must still be REQUIRE_APPROVAL for the exact action; explicit DENY always wins. The approval binding is validated against the current tenant/run/step/action/resource/plan/manifest/policy revision.
- Before a browser side effect, the authorization must be consumed once under the exact active queue lease. The immutable execution-grant row is an at-most-once authorization claim, not proof that the external action completed. It is bound to the exact queue worker identity and lease token; a replacement lease, even for the same worker ID, cannot reuse it. A crash after consumption intentionally prevents replay and may require a new run; this favors safety over automatic retry.

## Browser continuity

Resume starts in a new isolated browser process and context. It does not restore cookies, storage state, or a persistent profile from the paused worker. For a read-page checkpoint, the trusted cursor may identify the most recent prior navigation as context bootstrap; that bootstrap must not be recorded as replaying a completed logical step. The approved step itself remains the next logical action. This does not restore authentication or page-local state and may require the user to authenticate again through a separately designed, tenant-scoped credential provider. Credentials must not be stored in approval records, plans, queue rows, or audit events.

## Current implementation boundary

Currently implemented: tenant-scoped approval records, immutable decisions, requester/approver separation, atomic pause checkpoints, checkpoint-bound request digests, and PostgreSQL one-time approval consumption.  Migrations `0004_browser_approval_binding.sql` and `0005_browser_resume_attempts.sql` add immutable binding fields plus unique resume-attempt and tenant-scoped resume-outbox records. `PostgresBrowserApprovalResumeStore.consume_approved` locks and validates the approval/run/checkpoint, re-computes the digest, and atomically inserts the attempt, queues the run, appends audit events, and writes the outbox. Repeated consumption returns the same attempt. SQLite schema upgrades remain in place for checkpoint-bound approvals.

Implemented after the initial resume store: the PostgreSQL browser queue supports distinct `resume` jobs keyed by tenant + immutable attempt ID, alongside the original run job. Migration `0006_attempt_aware_browser_jobs.sql` replaces the queue's one-job-per-run uniqueness rule with separate partial unique indexes for normal runs and resume attempts. Migration `0007_browser_resume_lease_binding.sql` adds lease owner, token, and expiry to the durable resume-attempt row. `claim_for_lease` locks and validates the exact active queue lease and attempt, rejects mismatched worker/token/tenant/run identities, and permits lease replacement when a different active queue token supersedes the previous fence; this handles early retry/release before the old cached expiry. `assert_active_lease` rechecks queue and attempt identities at a point-in-time action boundary. This is not an atomic lock held across browser side effects, and it does not authorize an action or override policy.

New pure primitive: `src/agentproof/resume_cursor.py` recomputes the canonical plan digest, binds the cursor to tenant/run/attempt, verifies the exact approval action and hostname, validates the matching durable checkpoint event, and requires an ordered, contiguous event path of completed prior steps plus the started-but-unfinished approved step. For a read-page continuation it records the most recent earlier navigation as context bootstrap only. It never executes a browser action and never marks a prior step complete.

Durable cursor persistence is now implemented as evidence only. Migration `0008_browser_resume_cursors.sql` adds a tenant-RLS-protected, immutable cursor table. `PostgresBrowserApprovalResumeStore.derive_and_persist_cursor` loads the immutable plan through an injected trusted plan store, pages the tenant-scoped ordered run-event history, derives the cursor with the pure validator, and persists it. `persist_cursor` verifies the exact active queue lease, attempt binding, queued/non-cancelled run state, bootstrap resource, and recomputed checkpoint digest under row locks before inserting once; a conflicting existing cursor is rejected. `load_cursor` reconstructs the immutable value and revalidates its digest, bootstrap context, and run/step/action/resource/plan/manifest/policy bindings against the authoritative resume attempt. PostgreSQL integration coverage applies migration 0008 idempotently and exercises the authoritative derivation, persistence, reload, stale-lease rejection, and database-level immutability.

A pure continuation planner is now implemented in `src/agentproof/resume_plan.py`. It rechecks the expected tenant/run/attempt identity, immutable plan digest, manifest digest, cursor integrity digest, exact action, and canonical resource. It emits only the approved step and the uncompleted suffix, binding every instruction to its exact canonical hostname and preserving the checkpoint policy revision. For a read-page checkpoint it may prepend exactly one context-only navigation to the most recent earlier navigation URL; that bootstrap is explicitly NOT covered by the read approval and must receive its own fresh manifest + tenant-policy ALLOW decision. The planner is not an executor and cannot open a browser, consume a grant, or authorize a side effect. A separate pure gate in `src/agentproof/resume_authorization.py` evaluates every instruction through the manifest-bound policy engine. It binds the runtime agent slug and principal to the pinned manifest and original run requester. Only the exact `approved_action` instruction may pass through `validate_approved_browser_action`, and only when fresh policy still returns `REQUIRE_APPROVAL` with the same policy revision and exact checkpoint bindings. Bootstrap and continuation instructions require ordinary `ALLOW`; prior approval evidence cannot be reused for them. The gate returns evidence only: it does not check the live page URL, claim/heartbeat the queue lease, consume the durable execution grant, or execute a browser call. A single-instruction runtime primitive now exists as `PolicyGatedBrowserRuntime.execute_resume_instruction`. It requires an explicit expected worker identity; for the approved checkpoint it additionally requires the `ConsumedBrowserExecutionGrant` returned by the PostgreSQL store, matching tenant/run/attempt/step/action/resource/approval digest and manifest, and rechecks the active policy decision immediately before the action. Bootstrap and continuation accept only ordinary ALLOW and reject any approval/grant reuse. It checks run cancellation/status, exact URL or live-page hostname, consumes the normal action budget, uses the installed outbound request guard, applies the remaining run timeout, and writes bounded resume-step events. This primitive executes one instruction only; it does not itself claim or heartbeat a queue lease, and its caller must revalidate the active lease immediately before every call. Tests cover no replay of completed logical steps, context bootstrap separation, identity mismatch, plan/manifest mismatch, action/resource mismatch, and forged cursor digest.

Action-bound approval validation is implemented in `src/agentproof/approval_gate.py`: a fresh policy decision must be REQUIRE_APPROVAL, and approval evidence must match the exact tenant, run, requester, step, action, resource, plan digest, manifest digest, and policy revision. Explicit DENY is never overridden. Migration `0009_browser_resume_execution_grants.sql` adds a tenant-RLS-protected immutable one-time grant ledger. `PostgresBrowserApprovalResumeStore.consume_execution_grant` locks the active queue lease, attempt, cursor, and queued run, then inserts a unique grant row while the run is queued or already running (needed when a read checkpoint first reconstructs page context). Duplicate use, stale leases, cancelled/inactive runs, and binding mismatches fail closed. This is an at-most-once authorization claim; it is not an execution receipt and does not provide exactly-once external side effects.

Implemented: `TrustedBrowserResumeExecutor` composes the durable resume store, authoritative run/plan/registry/approval stores, immutable cursor, continuation planner, manifest-bound runtime factory, fresh per-instruction authorization, one-time grant consumption, and lease-fenced finalization. It claims only `job_kind=resume` jobs, rejects normal jobs, verifies the exact pinned manifest and tenant installation consent, creates a new isolated browser context while the run is queued, then transitions to running. Before every instruction it rechecks the exact queue lease, run cancellation/status, current policy revision, requester identity, manifest permission ceiling, and action-specific approval evidence. Only the exact approved instruction can consume the one-time grant, bound to the exact worker and lease token. The executor finalizes success only after isolated browser cleanup; failures before browser startup can now be finalized from queued state under the same lease. The existing `LeasedBrowserWorker` can consume it when explicitly supplied as its executor callback; deployment wiring and production service composition are still required. If a bootstrap or later continuation newly requires approval, execution fails closed and the run is finalized as failed rather than reusing the original approval. A separate human reapproval/pause flow and authenticated resume API are still pending. Do not enable this path in production until the PostgreSQL integration suite, CI, process/container isolation, and deployment wiring have all been verified.


## Lease-fenced attempt finalization

`PostgresBrowserApprovalResumeStore.finish_attempt` now finalizes the resume attempt and its authoritative run in one tenant-scoped transaction. It locks and verifies the exact unexpired `resume` queue job, worker ID and lease token; locks the matching claimed attempt and its lease binding; then locks the run and verifies it is still running. Success maps the attempt to `completed`; failure or cancellation maps it to `failed`, while the run receives the corresponding terminal status. The attempt lease fields are cleared and both the attempt outcome and run status-change events are appended in the same transaction. Cancellation can only finalize as cancelled after a durable cancellation request. Queue acknowledgement remains a separate operation and must still use the same queue fencing token. This is a lifecycle primitive, not a complete resume executor.
