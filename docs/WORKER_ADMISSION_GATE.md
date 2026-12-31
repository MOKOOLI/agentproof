# Worker admission gate

AgentProof exposes a thread-safe, process-local worker admission gate through PlatformComponents.worker_admission_gate.

- Call components.worker_admission_gate.disable() to stop the worker service from dispatching outbox rows or claiming additional browser jobs.
- Call components.worker_admission_gate.enable() to resume admission.
- The service checks the gate before dispatch and before each job in a batch.
- Lease reaping remains available as queue maintenance while admission is paused.

## Scope and limitations

This is an in-process admission control, not a distributed control plane. Every worker process must be paused independently. It does not cancel or terminate a browser job already executing; that job continues under its existing lease, timeout, policy, and cancellation controls. It is not a substitute for infrastructure-level worker shutdown, sandbox termination, or network egress isolation. Do not expose this method through a public API.


The process-local admission gate is distinct from the global database-backed
execution switch documented in `CONTROL_PLANE_KILL_SWITCH.md`. Both must
permit work: the local gate pauses one worker process; the global gate stops
run admission and worker execution across API/worker processes and cooperatively
cancels in-flight work.
