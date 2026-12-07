# Policy-gated browser runtime (read-only primitive)

**Status:** implemented as an embeddable Python primitive; not a hosted browser-worker service.

## What it does

`PolicyGatedBrowserRuntime` wraps an already-created Playwright-compatible page and an existing AgentProof `AgentProof` policy engine.

- `start()` installs a request interception guard before controlled navigation.
- `navigate(url)` accepts HTTPS only, exact allowlisted hostnames, and ports 443/default only.
- `read_page()` separately authorizes visible body-text extraction.
- Every navigation and read produces an AgentProof policy decision and audit entry.\n- Optionally connect a tenant-scoped run store; allowed actions atomically consume run budget and policy/navigation/read summaries are appended as durable events. Event payloads omit page text and URL query strings.
- Only an explicit `ALLOW` executes. `DENY` and `REQUIRE_APPROVAL` are fail-closed.
- The outbound guard blocks redirects, subresources, and other requests whose scheme/hostname is outside the exact allowlist.
- Read output is bounded; cookies, local storage, page scripts, arbitrary JavaScript, form submission, clicks, messages, and account changes are not exposed.

## Minimal integration

```python
from agentproof import (
    AgentProof,
    Policy,
    PolicyGatedBrowserRuntime,
    Principal,
)

# Load this policy from trusted administrator configuration.
policy = Policy.from_dict({
    "rules": [
        {
            "id": "research-navigation",
            "effect": "allow",
            "action": "browser.navigate",
            "resource": "www.example.com",
            "agents": ["research-agent"],
            "principals": ["user-123"],
        },
        {
            "id": "research-read",
            "effect": "allow",
            "action": "browser.read",
            "resource": "www.example.com",
            "agents": ["research-agent"],
            "principals": ["user-123"],
        },
    ]
})

engine = AgentProof(policy)
runtime = PolicyGatedBrowserRuntime(
    page,  # an already-created Playwright page
    engine,
    agent_id="research-agent",
    principal=Principal("user-123"),
    allowed_domains=("www.example.com",),
)

await runtime.start()
navigation = await runtime.navigate("https://www.example.com/")
if navigation.executed:
    result = await runtime.read_page()
```

## Security and deployment boundary

- The policy file and principal must come from trusted application configuration/authentication, not from an agent prompt or webpage.
- Call `start()` before any controlled browser navigation. The runtime refuses actions until the request guard is installed.
- Exact host allowlisting intentionally blocks third-party CDNs unless each hostname is explicitly granted.
- A redirect to a different host is blocked by request interception; the final host is also checked before navigation output is returned.
- This module does not launch or isolate Chromium, manage tenant browser profiles, store credentials, implement human approval pause/resume, stream events, schedule jobs, or expose a remote API.
- Hosted deployment still requires one isolated worker/context per run, egress network controls outside the browser process, durable audit, cancellation, budgets, and authenticated approvals for side effects.
- Do not use this primitive as evidence that a browser worker is sandboxed or production-ready.
