# Durable browser run ledger

**Status:** SQLite single-host prototype. This is not a distributed queue or hosted worker scheduler.

## Capabilities

- Tenant-scoped run records pinned to an agent slug and immutable version.
- Explicit lifecycle: queued, running, awaiting approval, succeeded, failed, cancelled.
- Validated state transitions; terminal states cannot be reopened.
- Append-only, monotonically sequenced run events.
- Atomic action-count budget consumption.
- Wall-clock duration budget checked before each action slot is consumed.
- Per-run page-text budget; the connected browser runtime automatically caps visible text to this value.
- Cancellation requests are durable; queued runs become cancelled immediately, while active workers must observe the flag and transition to cancelled.
- Event payloads are JSON-only and capped at 64 KiB.
- Cross-tenant reads and mutations are scoped by the authenticated tenant ID.

## Integration sketch

```python
from agentproof import BrowserRunStatus, SQLiteBrowserRunStore

store = SQLiteBrowserRunStore("./agentproof-runs.sqlite")
run = store.create_run(
    tenant_id="tenant-123",  # derive from authenticated identity
    created_by="user-456",   # derive from authenticated identity
    agent_slug="web-research",
    agent_version="1.2.0",
    max_actions=50,
    max_duration_seconds=600,
    max_page_chars=12000,
)

store.transition(run.tenant_id, run.run_id, BrowserRunStatus.RUNNING)
current = store.consume_action_budget(run.tenant_id, run.run_id)
store.append_event(
    run.tenant_id,
    run.run_id,
    "browser.navigation_completed",
    {"domain": "docs.example.com"},
)
```

Pass the same `store`, `run.tenant_id`, and `run.run_id` into `PolicyGatedBrowserRuntime`. Each policy-allowed browser action then consumes one action-budget slot atomically. Policy decisions and redacted navigation/read summaries are appended to the run event stream; visible page text and URL query strings are not stored.

## Important boundaries

- Never accept `tenant_id` or `created_by` from untrusted request bodies; resolve both from verified authentication and tenant membership.
- Event payloads must be redacted before persistence. Do not store passwords, cookies, bearer tokens, raw HTML, or sensitive page text.
- The SQLite store is for local development and one host. Use a transactional PostgreSQL implementation for multi-worker hosted deployments.
- The store records a duration limit and checks it before consuming each action budget; the worker must also enforce deadlines while waiting on navigation and network operations.
- The store does not launch browsers, dispatch jobs, stream events to clients, or implement human approval. The worker/orchestrator must connect those pieces and re-authorize every action through AgentProof.
- Cancellation is cooperative: a running worker must poll the cancellation flag through the run record and stop promptly.
