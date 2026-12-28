# Queue recovery, worker-pool, and tenant admission operations

## Bounded lease recovery

The PostgreSQL browser queue exposes:

```python
recovered = queue.reap_expired(batch_size=100)
```

The operation selects expired leases in expiry order using
`FOR UPDATE SKIP LOCKED`, updates only the selected rows, and returns the
number recovered. The batch size is bounded to 1–10,000 (default 100).

A reaper loop should call this operation repeatedly until it returns zero, then
sleep according to the deployment's recovery cadence. Multiple reaper processes
may run concurrently: row locks and `SKIP LOCKED` distribute eligible rows
without making one reaper wait on rows already being processed by another.

Expired jobs with remaining attempts return to `pending`; exhausted jobs become
`dead`. Lease owner, token, and expiry are cleared atomically. Existing
fencing remains authoritative: a worker holding an old token cannot heartbeat,
acknowledge, or fail a job after the lease has expired or been replaced.

## Worker pool scheduling

Use `job_kind="run"` for normal browser work and `job_kind="resume"` for
approval-bound continuation work. The queue's partial index on
`(job_kind, available_at, created_at)` supports these filtered claim paths.
An unfiltered worker remains available for backward compatibility, but
production deployments should use separate process identities and execution
boundaries for the two pools.

## Tenant queue admission limits

Both `enqueue` and `enqueue_resume` accept an optional `tenant_max_active`
limit. It counts pending and leased jobs across both job kinds; succeeded and
dead jobs do not consume capacity.

```python
queue.enqueue(tenant_id, run_id, tenant_max_active=25)
queue.enqueue_resume(
    tenant_id, run_id, approval_attempt_id, tenant_max_active=25
)
```

Quota-bearing admissions serialize with a tenant-scoped PostgreSQL advisory
transaction lock, then count active jobs and insert. Different tenants can
admit independently. Idempotent retries return the existing job without
consuming another slot, including at the quota ceiling.

Every producer for a quota-enforced tenant must consistently pass the limit.
Calls omitting it retain legacy unbounded behavior and must not be exposed to
untrusted producers. The guard limits queued work only; it does not constrain
CPU, memory, browser processes, bandwidth, or external tasks already running.

## Queue snapshots

For a compact aggregate snapshot, use the observable queue adapter:

```python
from agentproof.queue_observability import ObservablePostgresBrowserJobQueue

queue = ObservablePostgresBrowserJobQueue(database_url)
snapshot = queue.stats()
```

The snapshot is one aggregate SQL row and reports counts for pending, leased,
succeeded, dead, and expired leases; pending counts and oldest-pending ages are
also split across the fixed `run` and `resume` job kinds. An age is `None`
when that bucket has no pending jobs. The query intentionally does not group
by tenant and never returns tenant IDs, run IDs, URLs, page content, or secrets.

Export these values as gauges using only fixed status/job-kind labels. Keep
tenant-specific diagnostics in a separate access-controlled system rather than
turning tenant identifiers into metric labels.

## Operational metrics

Track expired leases recovered per batch, lease heartbeat failures,
stale-token rejections, queue claim latency, and empty-poll rate. Alert on
sustained growth in oldest pending age, repeated recovery batches that never
drain, dead-letter spikes, or heartbeat failures.

## Limits

Queue admission and aggregate visibility are not complete resource isolation.
These mechanisms do not enforce global CPU/memory budgets, browser process
limits, network egress controls, or OS/container sandboxing. They are not
evidence that hosted browser execution is production-safe.
