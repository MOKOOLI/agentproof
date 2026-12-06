# AgentProof

**Open-source runtime authorization and trust infrastructure for AI agents.**

AgentProof is building a framework-independent control layer that evaluates an agent's proposed tool action before execution. The goal is to make agent permissions explicit, bounded, reviewable, and portable across agent frameworks and tool protocols.

> **Status: early development (0.1.x).** The current release is an authorization-core prototype, not a production security boundary. Read the [threat model](docs/THREAT_MODEL.md).

## The problem

AI agents are moving from generating answers to taking actions: querying customer data, changing cloud resources, sending messages, deploying code, and triggering business workflows. Authentication alone does not answer whether a particular agent, acting for a particular principal, should perform a particular action on a particular resource right now.

AgentProof focuses on that decision point.

## What makes this approach useful?

- **Default-deny authorization:** no matching allow rule means deny.
- **Action-level scope:** evaluate agent, principal, action, resource, and roles.
- **Explicit approval state:** high-impact actions can be held rather than treated as allowed.
- **Deterministic decisions:** authorization is evaluated in trusted application code, not delegated to an LLM.
- **Inspectable evidence:** record the decision and matched rules, with a verifiable in-process hash chain.
- **Framework-neutral core:** integrations can be added without making one agent framework a dependency.

## Current implementation

| Capability | Status |
| --- | --- |
| Typed principal, action, decision models | Implemented |
| YAML/dict policy loading | Implemented |
| Default deny and deny-overrides | Implemented |
| Agent/principal/action/resource/role matching | Implemented |
| In-process hash-chained audit events | Implemented |
| Action-bound cryptographic approvals | Planned |
| MCP enforcement adapter | Planned |
| Durable audit storage and external checkpoints | Planned |
| Agent identity federation and credential lifecycle | Planned |

## Competitive position

AgentProof is not intended to replace mature authorization engines such as [Open Policy Agent](https://github.com/open-policy-agent/OPA) or [OpenFGA](https://github.com/openfga/openfga). Those projects provide powerful general-purpose policy and relationship authorization primitives. Nor should AgentProof claim to be the first agent security gateway: projects such as [Microsoft Agent Governance Toolkit](https://github.com/microsoft/agent-governance-toolkit) and [TrapDefense](https://github.com/hellocosmos/ai-security-gateway) already cover substantial parts of this space.

Our product hypothesis is narrower and testable:

1. Make a proposed agent action a canonical, inspectable authorization object.
2. Bind human approval to the exact action, identity, resource, policy version, and expiry.
3. Produce portable, independently verifiable decision/approval receipts.
4. Provide policy simulation and regression tests so teams can see what changed before deploying a policy.
5. Integrate with existing policy engines and agent protocols instead of forcing a proprietary control plane.

These are product hypotheses, not claims that all capabilities are implemented today. We will validate them against real developer workflows before expanding scope.

## First target users

- Developers shipping MCP-connected agents that can mutate business data.
- AI automation teams that need approval gates for payments, deployments, customer communications, or destructive operations.
- Platform/security teams that need evidence of which agent performed which action and under what authority.

## Quick start (development version)

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
pytest
```

Example policy: [examples/policy.yaml](examples/policy.yaml).

## Product and business model hypothesis

The core authorization SDK and protocol adapters should remain open source to earn developer adoption and trust. Potential paid offerings—only after validating demand—include a hosted policy control plane, team approval workflows, policy change history, centralized audit retention, compliance evidence exports, and enterprise identity integrations.

We will not gate basic security fixes or core enforcement behind a paid tier. Revenue must come from operational value, not from weakening the open-source core.

## Roadmap

See [ROADMAP.md](ROADMAP.md). The immediate priorities are:
1. Action canonicalization and immutable request digests.
2. Expiring, single-use approvals bound to the exact request.
3. A working MCP adapter with deny-by-default enforcement.
4. Policy simulation and regression tests.
5. External feedback from developers operating real agents.

## Security

Read [SECURITY.md](SECURITY.md) and [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md). Hash chaining in the current in-memory audit log is not immutable storage and does not protect against an attacker who can rewrite the entire log.

## Contributing

Issues, design feedback, threat-model review, and tested integrations are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT. See [LICENSE](LICENSE).
