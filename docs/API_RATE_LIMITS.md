# Browser API rate limits

AgentProof applies fixed-window limits to authenticated browser API mutations.
Limits are scoped by the server-derived tenant and user identity; request JSON
cannot choose either scope.

| Bucket | Default limit |
|---|---:|
| `browser.run.create` | 10 requests / 60 seconds |
| `browser.run.cancel` | 30 requests / 60 seconds |
| `browser.approval.request` | 20 requests / 60 seconds |
| `browser.approval.decide` | 30 requests / 60 seconds |
| `browser.run.resume` | 10 requests / 60 seconds |

The API returns HTTP 429 with a `Retry-After` header when a limit is exceeded.
The PostgreSQL store uses an atomic upsert under tenant RLS, so multiple API
processes share the same counters. Rows older than 48 hours are pruned during
a tenant's next rate-limit check. SQLite provides equivalent local-development
semantics only and is not a multi-host rate-limit authority.

The hosted `create_platform` and `create_api_platform` composition roots wire
the PostgreSQL limiter automatically. Callers constructing a router directly
must inject a rate limiter explicitly; omission preserves the existing
unlimited test/development behavior.

The API database role requires SELECT, INSERT, UPDATE, and DELETE on
`agentproof_api_rate_limits`. RLS remains forced and tenant-scoped. A database
failure is fail-closed: the request does not proceed when the limiter cannot
authorize it.

Rate limiting is not a substitute for per-tenant concurrency quotas, abuse
detection, a global emergency kill switch, or infrastructure-level browser
isolation. Those remain separate production-readiness requirements.
