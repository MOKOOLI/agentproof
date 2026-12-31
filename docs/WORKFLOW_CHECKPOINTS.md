# Durable workflow checkpoints

```python
from agentproof.postgres_browser_runs import PostgresBrowserRunStore
from agentproof.postgres_workflow_checkpoints import PostgresWorkflowCheckpointStore

runs = PostgresBrowserRunStore(database_url)
checkpoints = PostgresWorkflowCheckpointStore(runs)

saved = checkpoints.save(
    tenant_id, run_id, "step.completed",
    {"next_step": 4, "plan_digest": plan_digest},
    expected_sequence=3,
    idempotency_key="run-step-3-complete",
)
latest = checkpoints.latest(tenant_id, run_id)
```

Apply `migrations/0012_browser_workflow_checkpoints.sql` after the browser
control-plane migration. The migration is idempotent and enables/forces tenant
row-level security using the same transaction-local tenant context as the run
store.

Checkpoints are append-only and ordered per tenant/run. Writers provide the
sequence they observed; the store locks the parent run row, verifies that
sequence, and appends exactly one next version. Concurrent stale writers fail
with `CheckpointConflict`. Replaying an idempotency key with identical
checkpoint key and canonical state returns the original record; reusing it for
different content raises `CheckpointIdempotencyConflict`.

The store canonicalizes JSON, rejects non-finite numbers and non-JSON values,
caps each state payload at 64 KiB, and verifies its SHA-256 digest when reading.
Use digests and compact cursors rather than raw page content. Do not persist
cookies, authorization headers, passwords, API keys, raw DOM/page bodies,
untrusted instructions, or browser profile data in checkpoint state.

A checkpoint is durable evidence of a workflow cursor, not proof that an
external browser side effect did or did not happen. Executors must make each
step idempotent where possible and reconcile ambiguous outcomes before replay.
This store does not itself implement a DAG scheduler, exactly-once external
effects, or OS/container process recovery. Public hosted browser execution
remains NO-GO until the production readiness gates are met.
