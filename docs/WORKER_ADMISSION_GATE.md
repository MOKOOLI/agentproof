# Worker admission control

The hosted worker platform uses a durable PostgreSQL control row shared by all worker processes.

- The worker service refreshes the control state before queue maintenance, dispatch, and each new job claim.
- A missing row, invalid state, or database read failure closes admission. The process retries on its next polling cycle rather than permanently disabling itself.
- The PostgreSQL queue enforces the control row inside the same transaction as a claim. It takes a shared row lock, so a committed pause transition serializes with new claims.
- Active jobs are fenced by the control epoch. Lease heartbeats verify that the worker's claimed epoch is still current; a pause or pause/resume cycle causes heartbeat failure and cooperative executor cancellation.
- Browser executor cancellation remains cooperative. The executor must close its browser context in its cancellation/finally path. A process that ignores cancellation must be terminated by its OS/container supervisor.

## Operational requirements

Apply migration `0016_worker_control_state.sql` before starting workers. Grant the worker role SELECT on `agentproof_worker_control`; grant only the separately authorized control-plane role the mutation permissions it needs. The migration intentionally does not grant runtime privileges.

This mechanism fences new claims after the durable pause is committed and active jobs at their next heartbeat. It does not guarantee exactly-once external side effects, undo a side effect that already occurred, or replace OS-level browser sandboxing and network egress isolation. Active-job propagation is bounded by the worker heartbeat interval; configure it below the maximum acceptable incident-response latency.
