# AgentProof

**Open-source runtime authorization and trust infrastructure for AI agents.**

AgentProof is a framework-independent control layer that evaluates an agent's proposed tool action before execution. It aims to make agent permissions explicit, bounded, reviewable, and portable across agent frameworks and tool protocols.

> **Status: early development (0.1.x).** The authorization SDK is an experimental prototype. The hosted browser/marketplace work now merged to main is an advanced implementation prototype, not a production-hosted service. Do not expose browser execution publicly until the deployment security gates in docs/PRODUCTION_READINESS.md pass.

## Product boundary

AgentProof has two related but distinct deliverables:

1. **Authorization SDK (core):** deterministic policy decisions, fail-closed execution guards, approvals, signed evidence, and integrations.
2. **Hosted platform prototype (in main):** a browser-run control API, marketplace registry, PostgreSQL-backed queue and stores, isolated Playwright runtime primitives, and approval/resume orchestration.

The second deliverable is not yet a complete SaaS application. This repository does not currently provide a finished customer dashboard, hosted identity provider, production browser fleet, billing system, or public multi-tenant deployment. The browser sandbox image is a build artifact, not proof of OS/network isolation.

## Current capabilities

- **Default-deny authorization:** no matching allow rule means deny.
- **Action-level scope:** evaluate agent, principal, action, resource, and roles.
- **Fail-closed execution guard:** the application executor is called only after an ALLOW decision; DENY and REQUIRE_APPROVAL never execute the tool.
- **MCP server example:** a real MCP server demonstrates an allowed read tool and a delete tool held for approval.
- **MCP OAuth identity mapping:** optional authenticated server resolves agent, issuer-namespaced principal, roles, and OAuth client separately from verifier-validated access-token claims.
- **Action-bound approvals:** opaque, expiring, single-use tokens are bound to a canonical SHA-256 digest of the request and policy version.
- **Signed approval evidence:** optional Ed25519 receipts make consumed approvals independently verifiable across services; they do not claim that a tool executed.
- **Durable approval storage:** SQLite supports same-host use; optional PostgreSQL backend uses row-level locking for multi-host single-use consumption.
- **Authenticated approver integration:** injected identity-resolution and authorization callbacks issue grants only for verified, authorized humans and REQUIRE_APPROVAL decisions.
- **Policy simulation:** compare old and proposed policies against an explicit action corpus without executing tools or mutating audit logs.
- **Deterministic decisions:** authorization is evaluated in application code, not delegated to an LLM.
- **Inspectable evidence:** record decisions and matched rules with a verifiable in-process hash chain.
- **Execution outcome evidence:** structured caller-emitted records for observed ALLOW execution outcomes; not remote attestation or proof of third-party side effects.
- **Framework-neutral core:** integrations can be added without making one agent framework a dependency.

### Browser and marketplace prototype (in main)

The hosted platform implementation additionally contains:
- Versioned Agent manifests, safe ZIP inspection, immutable artifact digests, and tenant installation consent.
- Authenticated Marketplace and Browser Run API routers, a generic OIDC verifier, PostgreSQL tenant memberships, separate API-only/worker-only process factories, and a signal-aware worker entry point (a production IdP is not configured).
- SQLite/PostgreSQL run and approval stores, a PostgreSQL Marketplace registry, PostgreSQL queue/outbox primitives, atomic manifest-bound run+plan creation, plan-gated dispatch, tenant/user-scoped 24-hour idempotency, tenant-scoped RLS migrations, and lease-fenced worker consumers.
- Read-only Playwright browser primitives with per-action policy evaluation and bounded run budgets.
- Durable approval checkpoints, one-time resume scheduling records, and a dedicated trusted resume executor with per-instruction re-authorization.
- A non-root Chromium image base, a signal-aware agentproof-worker entry point, and an egress-gateway design contract.

These are library components and prototypes. A natural-language planner, finished dashboard, hosted identity configuration, production runtime factory, external worker supervision, per-job container/VM launching, enforced default-deny network egress, artifact lifecycle, quotas, rate limiting, and end-to-end deployment validation remain outstanding. See ROADMAP.md, docs/BROWSER_API.md, docs/WORKER_DEPLOYMENT.md, docs/MARKETPLACE_DATABASE_ROLES.md, docs/PRODUCTION_READINESS.md, and docs/PLATFORM_ARCHITECTURE.md.

## The problem

AI agents are moving from generating answers to taking actions: querying customer data, changing cloud resources, sending messages, deploying code, and triggering business workflows. Authentication alone does not answer whether a particular agent, acting for a particular principal, should perform a particular action on a particular resource right now.

AgentProof focuses on that decision point.

## Quick start

Install the core SDK:

~~~bash
python -m pip install -e ".[dev]"
pytest
~~~

Install the optional MCP integration and run the local demonstration server:

~~~bash
python -m pip install -e ".[mcp]"
python examples/mcp_server.py
~~~

## Simulate a policy change

Before deploying a changed policy, compare it against representative actions from your tests or captured workload:

~~~python
from agentproof import Policy, ToolAction, simulate_policy_change

current = Policy.from_yaml("policies/current.yaml")
candidate = Policy.from_yaml("policies/candidate.yaml")
representative_actions: list[ToolAction] = load_security_test_corpus()
report = simulate_policy_change(current, candidate, representative_actions)

for change in report.newly_allowed:
    print("NEW ALLOW:", change.action.action, change.action.resource)
for change in report.newly_denied:
    print("NEW DENY:", change.action.action, change.action.resource)
for change in report.approval_requirement_changes:
    print("APPROVAL CHANGE:", change.action.action, change.action.resource)
~~~

Simulation only covers the action corpus supplied by the caller. It is not proof that all production traffic or possible actions have been tested. See docs/POLICY_SIMULATION.md.

## Durable and authenticated approvals

The default in-memory approval store is intended for tests and single-process prototypes. For durable same-host operation, use SQLiteApprovalStore. For multi-host deployments, install agentproof[postgres] and use PostgresApprovalStore; it uses PostgreSQL transactions and row-level locks. Both stores persist only token digests, not raw bearer tokens.

For a host application with an established identity provider, AuthenticatedApprovalService accepts a trusted server-side identity resolver and an action-level authorization callback. It rejects missing identities, unauthorized approvers, and requests that do not have a REQUIRE_APPROVAL decision. It does not provide login, SSO, MFA, or an approval UI. See docs/APPROVALS.md and docs/AUTHENTICATED_APPROVALS.md.

## Implementation status

| Capability | Status |
| --- | --- |
| Typed action, principal, and decision models | Implemented |
| Default deny and deny-overrides | Implemented |
| In-process hash-chained audit events | Implemented (not immutable storage) |
| Action-bound, expiring one-time approvals | Implemented |
| SQLite durable atomic approval store | Implemented (single-host) |
| Authenticated approver integration hooks | Implemented (host supplies trusted identity and authorization callbacks) |
| Framework-neutral fail-closed execution guard | Implemented |
| MCP SDK v2 server example and protocol tests | Implemented |
| MCP OAuth resource-server integration | Implemented (injectable verifier; not a turnkey IdP) |
| Policy comparison and regression simulation | Implemented (only supplied action corpus) |
| PostgreSQL multi-host approval store | Implemented (optional psycopg 3 adapter; see CI integration tests) |
| Approval UI and SSO/MFA integration | Planned |
| Signed Ed25519 approval receipts | Implemented (optional cryptography dependency; key custody and trust distribution remain host responsibilities) |
| Durable audit backend and external checkpoints | Planned |

## Competitive position

AgentProof is not intended to replace mature authorization engines such as Open Policy Agent or OpenFGA, nor claim to be the first agent security gateway. Existing products already cover important parts of agent authorization and governance.

Our product hypothesis is narrower and testable:
1. Make every proposed agent action a canonical authorization object.
2. Bind human approval to the exact action, identity, resource, policy version, and expiry.
3. Produce portable, independently verifiable decision and approval receipts.
4. Provide policy simulation and regression tests before deployment.
5. Integrate with existing policy engines and agent protocols.

These are product hypotheses, not claims that all capabilities exist today.

## First target users

- Developers shipping MCP-connected agents that can mutate business data.
- AI automation teams that need approval gates for payments, deployments, customer communications, or destructive operations.
- Platform/security teams that need evidence of which agent performed which action and under what authority.

## Product and business model hypothesis

Keep the core authorization SDK and protocol adapters open source. Potential paid offerings—after validating demand—include a hosted policy control plane, team approval workflows, policy history, centralized audit retention, compliance evidence exports, and enterprise identity integrations. Do not gate core security fixes or enforcement behind a paid tier.

## Roadmap

See ROADMAP.md. No hosted browser execution should be enabled until the production readiness gates pass.

## Security

Read SECURITY.md, docs/THREAT_MODEL.md, docs/APPROVALS.md, docs/AUTHENTICATED_APPROVALS.md, and docs/MCP_AUTHENTICATION.md. Hash chaining in the in-memory audit log is not immutable storage. Browser deployment security boundaries are described in docs/BROWSER_EGRESS_GATEWAY.md and deploy/browser-sandbox/README.md.

## Contributing

Issues, design feedback, threat-model review, and tested integrations are welcome. See CONTRIBUTING.md.

## License

MIT. See LICENSE

## Run policy checks in CI

Validate a policy:

~~~bash
agentproof validate policies/current.yaml
~~~

Compare a candidate policy against a version-controlled action corpus:

~~~bash
agentproof simulate --current policies/current.yaml --proposed policies/candidate.yaml --actions tests/security_actions.yaml --fail-on-new-allow
~~~

The command exits with status 2 when the selected regression condition is met, making it suitable for a CI gate. The corpus should include representative roles, resources, destructive operations, and approval-required actions. Simulation only covers supplied actions.
