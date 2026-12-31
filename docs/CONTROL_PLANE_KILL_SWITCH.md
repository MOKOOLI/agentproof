# Global browser-execution kill switch

Migration 0016 creates a global control-plane flag and an append-only change
ledger. The flag is initialized to **disabled**. Missing flag rows and
PostgreSQL authority failures are treated as disabled.

## What it stops

When the switch is disabled:

- The authenticated API rejects new browser runs and approved-run resumes
  with HTTP 503.
- The worker stops reaping/dispatching browser outbox rows and does not claim
  new queue jobs.
- A worker that already owns a job checks the flag on each lease heartbeat (5-second default in hosted platform factories).
  If disabled, it cooperatively cancels the executor and marks the leased job
  terminal/non-retryable rather than automatically retrying it.
- Approval decisions and run cancellation remain available so operators can
  resolve or stop existing work.

Cancellation is cooperative. If a browser executor or browser process does
not respond to cancellation, the deployment supervisor must terminate the
worker container/process. The database switch is not a substitute for
per-job OS isolation, process supervision, or network egress enforcement. It
does not roll back external side effects already performed.

## Database roles

API and worker roles receive SELECT-only access to
`agentproof_control_plane_flags`. They cannot change the switch or write
audit events. Provision a separate `agentproof_control_plane_ops` role with
SELECT/UPDATE on the flag table and SELECT/INSERT on the event table, following
`MARKETPLACE_DATABASE_ROLES.md`. Do not give this credential to the API or
worker process.

## Operator command

Apply migrations through 0016 and provision the operations role before use.
Set `AGENTPROOF_CONTROL_PLANE_OPS_DSN` only in a trusted operations shell,
then run:

```bash
agentproof-control-plane \
  --disable-browser-execution \
  --actor "incident-commander" \
  --reason "Contain suspected browser worker compromise"
```

Re-enable only after investigation and isolation verification:

```bash
agentproof-control-plane \
  --enable-browser-execution \
  --actor "incident-commander" \
  --reason "Containment complete; staging checks passed"
```

Every change is committed with previous/new state, actor, reason, and timestamp
in `agentproof_control_plane_flag_events`. The command prints the resulting
state but never prints the DSN. No public HTTP route can toggle this flag.

## Rollout safety

- A fresh migration defaults the flag to disabled.
- API and worker DB roles must be non-superuser, non-owner, and
  `NOBYPASSRLS`; only the dedicated operations role may update the flag.
- Test disable/enable in staging, including an active leased job, before
  production use.
- A disabled flag does not mean browser execution is production-ready.
  Public execution remains NO-GO until per-job OS/network isolation and
  enforced egress controls have independent staging evidence.
