# AgentProof

**Open-source runtime authorization and trust infrastructure for AI agents.**

AgentProof is a framework-independent control layer that evaluates an agent's proposed tool action before execution. It aims to make agent permissions explicit, bounded, reviewable, and portable across agent frameworks and tool protocols.

> **Status: early development (0.1.x).** This is an experimental SDK prototype, not a production security boundary. Read the threat model, approval limitations, and MCP OAuth identity guide.

## The problem

AI agents are moving from generating answers to taking actions: querying customer data, changing cloud resources, sending messages, deploying code, and triggering business workflows. Authentication alone does not answer whether a particular agent, acting for a particular principal, should perform a particular action on a particular resource right now.

AgentProof focuses on that decision point.

## Current capabilities

- **Default-deny authorization:** no matching allow rule means deny.
- **Action-level scope:** evaluate agent, principal, action, resource, and roles.
- **Fail-closed execution guard:** the application executor is called only after an ALLOW decision; DENY and REQUIRE_APPROVAL never execute the tool.
- **MCP server example:** a real MCP server demonstrates an allowed read tool and a delete tool held for approval.
- **MCP OAuth identity mapping:** optional authenticated server resolves agent, issuer-namespaced principal, roles, and OAuth client separately from verifier-validated access-token claims.
- **Explicit approval state:** high-impact actions can be held rather than treated as allowed.
- **Action-bound approvals:** opaque, expiring, single-use tokens are bound to a canonical SHA-256 digest of the request and policy version.
- **Deterministic decisions:** authorization is evaluated in application code, not delegated to an LLM.
- **Inspectable evidence:** record decisions and matched rules with a verifiable in-process hash chain.
- **Framework-neutral core:** integrations can be added without making one agent framework a dependency.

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

The MCP demo exposes two tools:

| Tool | Policy result | Side effect |
| --- | --- | --- |
| read_document | ALLOW | Reads the in-memory demo document |
| delete_document | REQUIRE_APPROVAL | Held; document is not deleted |

The tests use the official MCP SDK's in-memory Client to exercise the MCP tool protocol. They do not prove HTTP OAuth enforcement; the SDK's in-memory client bypasses the HTTP authorization layer.

For a protected Streamable HTTP server, inject your own trusted OAuth TokenVerifier into create_authenticated_server. The verifier must validate token cryptography/introspection, issuer, expiry, audience/resource, and claim provenance. AgentProof then maps the verified iss, sub, agent_id, and optional roles claims into distinct identity fields. Read docs/MCP_AUTHENTICATION.md.

**Important identity boundary:** the local demo uses a fixed demo-operator principal and is intentionally unauthenticated. The authenticated integration never treats model-supplied arguments or arbitrary request headers as identity. The OAuth client ID is recorded separately from the principal.

## Implementation status

| Capability | Status |
| --- | --- |
| Typed principal, action, and decision models | Implemented |
| YAML/dict policy loading | Implemented |
| Default deny and deny-overrides | Implemented |
| Agent/principal/action/resource/role matching | Implemented |
| In-process hash-chained audit events | Implemented |
| Canonical action digest and one-time approval primitives | Implemented (in-memory prototype) |
| Framework-neutral fail-closed execution guard | Implemented |
| MCP SDK v2 server example and in-memory protocol tests | Implemented (demo identity only) |
| MCP OAuth resource-server integration and verified-claim mapping | Implemented (injectable verifier; not a turnkey IdP) |
| Durable approval and audit storage | Planned |
| External audit checkpoints and verifiable receipts | Planned |
| Signed human-approver identity and approval workflow | Planned |
| Policy simulation and regression testing | Planned |

## Competitive position

AgentProof is not intended to replace mature authorization engines such as Open Policy Agent or OpenFGA. Those projects provide powerful general-purpose policy and relationship authorization primitives. Nor should AgentProof claim to be the first agent security gateway: projects such as Microsoft Agent Governance Toolkit and TrapDefense already cover substantial parts of this space.

Our product hypothesis is narrower and testable:

1. Make a proposed agent action a canonical, inspectable authorization object.
2. Bind human approval to the exact action, identity, resource, policy version, and expiry.
3. Produce portable, independently verifiable decision/approval receipts.
4. Provide policy simulation and regression tests so teams can see what changed before deploying a policy.
5. Integrate with existing policy engines and agent protocols instead of forcing a proprietary control plane.

These are product hypotheses, not claims that all capabilities are implemented today. The current approval primitive does not yet provide human identity authentication, durable distributed replay protection, or a signed receipt. OAuth identity mapping requires a correctly implemented external token verifier.

## First target users

- Developers shipping MCP-connected agents that can mutate business data.
- AI automation teams that need approval gates for payments, deployments, customer communications, or destructive operations.
- Platform/security teams that need evidence of which agent performed which action and under what authority.

## Product and business model hypothesis

The core authorization SDK and protocol adapters should remain open source to earn developer adoption and trust. Potential paid offerings—only after validating demand—include a hosted policy control plane, team approval workflows, policy change history, centralized audit retention, compliance evidence exports, and enterprise identity integrations.

We will not gate basic security fixes or core enforcement behind a paid tier. Revenue must come from operational value, not from weakening the open-source core.

## Roadmap

See ROADMAP.md. Immediate priorities:
1. Add an authenticated human-approver workflow and bind approvals to verified approver identity.
2. Add a durable atomic approval store and external audit checkpoints.
3. Build policy simulation and regression tests.
4. Get feedback from developers operating real agents.

## Security

Read SECURITY.md, docs/THREAT_MODEL.md, docs/APPROVALS.md, and docs/MCP_AUTHENTICATION.md. The in-memory approval store is not distributed replay protection. Hash chaining in the in-memory audit log is not immutable storage and does not protect against an attacker who can rewrite the entire log.

## Contributing

Issues, design feedback, threat-model review, and tested integrations are welcome. See CONTRIBUTING.md.

## License

MIT. See LICENSE.
