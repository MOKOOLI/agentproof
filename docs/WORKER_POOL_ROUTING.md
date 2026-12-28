# Dedicated browser worker pools

AgentProof queue rows have two execution kinds:

- `run`: a normal browser run.
- `resume`: a continuation tied to one immutable approval attempt.

The queue supports an optional `job_kind` filter on `claim`. A worker configured with
`job_kind="run"` can only lease normal jobs; a worker configured with
`job_kind="resume"` can only lease approval-resume jobs. Omitting the filter
preserves the legacy mixed-pool behavior for local development and migrations.

## Configure separate workers

Create distinct worker processes (and preferably distinct deployment identities)
for normal and resume execution. Each process receives only its trusted executor.

```python
from agentproof.distributed_worker import LeasedBrowserWorker

normal_worker = LeasedBrowserWorker(
    queue,
    worker_id="browser-run-worker-01",
    job_kind="run",
)

resume_worker = LeasedBrowserWorker(
    queue,
    worker_id="browser-resume-worker-01",
    job_kind="resume",
)
```

Each worker's `run_once(executor)` passes its configured kind into the atomic
PostgreSQL claim query. The filter is applied inside the `FOR UPDATE SKIP LOCKED`
candidate selection, not after a job has been leased. A worker therefore does
not temporarily own a job that belongs to the other executor class.

## Safety properties

- The default `None` filter remains backward-compatible and can claim either kind.
- Invalid kinds fail before any database operation.
- The existing one-time lease token, expiry check, heartbeat, acknowledgement,
  retry, and dead-letter fencing remain unchanged.
- Resume jobs remain unique by tenant and immutable attempt ID.
- The worker-pool filter is scheduling isolation, not authorization. Executors
  must still load authoritative run/attempt state and verify identity, policy,
  approval checkpoint, installation consent, and active lease before acting.
- Do not share browser profiles, cookies, credentials, or writable filesystem
  state between worker pools. Deployment-level process/container isolation is
  still required.

## Validation

The PostgreSQL queue integration suite verifies that run workers cannot claim
resume jobs and resume workers cannot claim normal jobs. The distributed-worker
unit suite verifies that the configured kind reaches the queue claim operation.
These tests must pass in CI with the repository's configured PostgreSQL service;
this document is not evidence of a deployed isolation boundary.
