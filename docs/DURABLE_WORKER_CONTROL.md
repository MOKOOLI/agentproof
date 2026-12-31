# Durable Worker Admission Control

Migration: 0016_durable_worker_control.sql

This migration adds a singleton PostgreSQL control row and an append-only
operator event ledger. PostgresWorkerControlStore.read_state() is the runtime
read path. set_enabled() is privileged and must only be called after trusted
platform-admin authentication and authorization. No public API route is
created by this change.

## Disable semantics

A disable transition increments the monotonic epoch, records the actor/reason,
and in the same transaction changes every currently leased browser job to
terminal dead with worker_control_disabled, clearing its lease identity.
Subsequent heartbeat/acknowledgement operations using the old lease token
fail. Jobs are deliberately not requeued because the executor may already
have performed an external side effect. Operators must inspect run/audit
evidence and decide on a new, explicitly authorized run.

The transaction serializes competing control updates with FOR UPDATE and
uses expected_epoch compare-and-swap to reject stale operator actions.
Re-enabling creates a new epoch; it does not revive interrupted jobs.

## Database roles

- Worker runtime: SELECT on agentproof_worker_control; normal queue DML
  needed for claims/heartbeats; no control-table writes.
- Platform control operator: SELECT/UPDATE on the singleton control row,
  INSERT on the event ledger, and UPDATE on active queue leases. Do not grant
  these privileges to tenant API users or marketplace agents.
- Migration role: owns DDL and trigger creation.

The migration does not create grants because deployment role names vary.
Apply it through the existing migration-only deployment path.

## Runtime wiring and limits

The platform factory now gives the worker a read-only control-store connection.
The service checks the durable state before dispatch and before each batch
claim. The PostgreSQL queue also takes a shared lock on the singleton control
row in the same transaction as a claim, so a concurrent disable either wins
before the claim or waits and then revokes that newly created lease. A control
database read error propagates and prevents dispatch/claim (fail closed).

Disabling changes leased jobs to terminal dead in the same transaction as the
epoch update. The worker heartbeat then detects the revoked lease and cancels
its executor on the next heartbeat check. This is bounded by the configured
heartbeat interval; it is not an instantaneous OS process kill. Executors
must still cooperate with cancellation and clean up browser contexts. If an
external side effect may already have happened, the job remains terminal and
is not automatically retried.

The platform factory requires migration 0016 before startup. The control
store write method must be used only with a separate privileged operator
credential after platform-admin authentication and authorization. No public
admin endpoint is included. Public browser execution remains disabled pending
OS/network sandbox and staging evidence.
