# Approval Resume Protocol (design contract)

**Status: design specified; execution resume is not implemented.** Existing approval records are durable evidence only. This document defines the conditions that must be met before a future implementation may resume a paused browser run.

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
3. `APPROVED`: a different authenticated tenant administrator records a one-time decision against the exact request digest. This is evidence only; it does not itself execute or enqueue work.
4. `RESUME_QUEUED`: a transaction atomically consumes the approval for resume, transitions the run back to `QUEUED`, writes an outbox event, and records the resume attempt ID. The approval may not be consumed twice.
5. `RUNNING`: a new worker lease loads all authoritative data again and validates the resume attempt before opening a fresh isolated browser context.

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
- The approved step must be marked consumed atomically with the action's durable execution claim. A crash after the external browser side effect but before recording completion remains an at-least-once side-effect hazard; this protocol therefore stays read-only until side-effect idempotency is designed.

## Browser continuity

Resume starts in a new isolated browser process and context. It does not restore cookies, storage state, or a persistent profile from the paused worker. The worker must navigate from the trusted plan and re-read the page before acting. This may require the user to authenticate again through a separately designed, tenant-scoped credential provider; credentials must not be stored in approval records, plans, queue rows, or audit events.

## Current implementation boundary

Currently implemented: tenant-scoped approval records, immutable one-time decisions, requester/approver separation, audit events, an atomic durable pause checkpoint containing the step index/action/canonical hostname/plan/manifest/policy revision, and approval request digests bound to tenant, requester, run, and those exact checkpoint values. SQLite upgrades existing approval tables in place; PostgreSQL uses migration `0004_browser_approval_binding.sql`. Legacy approval rows without checkpoint bindings remain readable but are not resume-eligible.

Not yet implemented: atomic approval consumption plus resume outbox, resume queue scheduling, one-time execution evidence, and executor revalidation. Do not expose a resume endpoint or automatically requeue approved runs until all of these are implemented and integration-tested.