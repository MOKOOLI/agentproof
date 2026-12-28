# Queue recovery, worker-pool, tenant admission, and observability

## Bounded lease recovery

```python
recovered = queue.reap_expired(batch_size=100)
```

Expired leases are selected in expiry order with `FOR UPDATE SKIP LOCKED`,
updated in a bounded batch, and returned as a count. The batch size is limited
to 1–10,000 (default 100). Repeat until zero to drain a backlog. Expired jobs
with attempts remaining return to pending; exhausted jobs become dead. Lease
owner, token, and expiry are cleared atomically.

## Worker pool scheduling

Use `job_kind="run"` for normal browser work and `job_kind="resume"` for
approval-bound continuation work. The partial index on
`(job_kind, available_at, created_at)` supports filtered claim paths. Prefer
separate worker process identities and execution boundaries for the pools.

## Tenant queue admission limits

Both `enqueue` and `enqueue_resume` accept an optional `tenant_max_active`.
It counts pending and leased jobs across both job kinds; succeeded and dead jobs
do not consume capacity.

```python
queue.enqueue(tenant_id, run_id, tenant_max_active=25)
queue.enqueue_resume(
    tenant_id, run_id, approval_attempt_id, tenant_max_active=25
)
```

Quota-bearing admissions serialize with a tenant-scoped PostgreSQL advisory
transaction lock, then check for an existing idempotent job, count active jobs,
and insert. This order ensures concurrent retries return the same job even at
the quota ceiling. Different tenants can admit independently.

Every producer for a quota-enforced tenant must consistently pass the limit.
Calls omitting it retain legacy unbounded behavior and must not be exposed to
untrusted producers. The guard limits queued work only; it does not constrain
CPU, memory, browser processes, bandwidth, or external tasks already running.

## Queue snapshots

```python
from agentproof.queue_observability import ObservablePostgresBrowserJobQueue

queue = ObservablePostgresBrowserJobQueue(database_url)
snapshot = queue.stats()
```

The single-row aggregate reports pending, leased, succeeded, dead, and expired
lease counts, plus pending counts and oldest-pending ages split across fixed
`run` and `resume` kinds. It does not group by tenant or expose tenant IDs,
run IDs, URLs, page content, or secrets. Export only fixed status/job-kind
labels; keep tenant diagnostics in a separate access-controlled system.

## Operational metrics and limits

Track expired leases recovered per batch, heartbeat failures, stale-token
rejections, claim latency, empty-poll rate, and oldest pending age. Queue
admission and aggregate visibility are not resource isolation: they do not
enforce CPU/memory budgets, browser process limits, network egress controls, or
OS/container sandboxing. They are not evidence that hosted browser execution
is production-safe.


## Bounded browser execution

Workers may opt into a hard async execution deadline:

```python
worker = LeasedBrowserWorker(
    queue,
    worker_id="browser-worker-1",
    lease_seconds=90,
    execution_timeout_seconds=900,
)
```

The deadline is disabled by default for backward compatibility. When configured,
it must be greater than zero and no more than 24 hours. If it expires, the
worker cancels the executor task, stops heartbeats, verifies that its lease is
still authoritative, and records a non-retryable `ExecutionTimeout` failure.
It deliberately does not retry automatically: a timed-out browser action may
already have produced an external side effect.

Executors must handle `asyncio.CancelledError` and close browser contexts,
pages, subprocesses, and temporary resources in `finally` blocks. Task
cancellation is cooperative; it is not an OS-level kill boundary. A blocked
native call, detached subprocess, or non-cooperative executor can outlive the
async task. Production deployments still require process/container deadlines,
resource limits, and OS/network isolation.


### Tuning bounded lease recovery

The worker service exposes `reap_batch_size` (default `100`, valid range
`1..10000`) and passes it to queue adapters that support the keyword. This
caps the number of expired leases recovered in one service cycle and lets
operators trade recovery throughput against database transaction size and
lock contention. Older queue adapters with a zero-argument `reap_expired()`
remain supported. Prefer smaller batches under high write contention; increase
gradually while observing recovery latency and database load.


### Bounded worker batches

`BrowserWorkerService` can consume up to `max_jobs_per_cycle` jobs after one
lease-recovery pass and one trusted-tenant outbox-dispatch pass (default 10,
valid range `1..500`). This reduces repeated control-plane and database work
when the queue is busy. The service checks its shutdown event between jobs;
an already-running job follows the worker's own execution deadline and lease
fencing. Set a smaller batch for faster fairness across worker processes, or
increase it when throughput is more important than cycle-level fairness.


## Durable workflow checkpoints

Use `PostgresWorkflowCheckpointStore` for compact, tenant-scoped recovery
cursors. Apply migration `0012_browser_workflow_checkpoints.sql` after the
control-plane schema. Checkpoint writes are append-only, SHA-256 verified,
limited to 64 KiB, and protected by PostgreSQL RLS. Writers must provide the
last sequence they observed; stale concurrent writes fail closed. Idempotent
replays with identical content return the original checkpoint.

Persist step identifiers, bounded cursors, and evidence digests only. Never
persist credentials, cookies, authorization headers, raw DOM/page content, or
untrusted instructions. A checkpoint does not provide exactly-once external
side effects: after a crash, an executor must reconcile ambiguous browser
actions before replaying a step.
