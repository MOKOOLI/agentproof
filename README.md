# AgentProof

**The open-source trust and security layer for AI agents.**

AgentProof is a model- and framework-independent execution control layer for AI agents. It evaluates tool actions against explicit policies before execution, supports human approval for sensitive actions, and produces verifiable audit evidence.

> **Project status:** Early development. The public API and security guarantees are evolving. Do not use this version as the sole security boundary for production systems.

## Why AgentProof?

AI agents can call tools that read data, modify systems, send messages, or trigger financial and operational workflows. Prompt instructions are not an authorization boundary.

AgentProof is designed to put deterministic, testable policy enforcement between an agent and the tools it can invoke.

## Design goals

- **Default deny:** an action is denied unless an applicable policy explicitly permits it.
- **Action-level authorization:** evaluate the principal, agent, action, resource, and context for each tool call.
- **Human approval:** sensitive actions can require an explicit approval decision.
- **Framework independence:** keep the core usable without binding it to one agent framework or model provider.
- **Auditable decisions:** record why an action was allowed, denied, or held for approval.
- **Small and inspectable core:** prioritize a compact policy engine over a sprawling control plane.

## Initial decision model

| Decision | Meaning |
| --- | --- |
| `ALLOW` | Policy explicitly permits the action |
| `DENY` | No policy permits the action, or a policy explicitly denies it |
| `REQUIRE_APPROVAL` | The action is held for an external human approval workflow |

The first release focuses on deterministic authorization primitives. Tool execution, identity federation, remote approval services, and production-grade tamper-evident storage will be introduced only with explicit threat models and tests.

## Planned architecture

1. **Python SDK** — typed request and decision models.
2. **Policy engine** — explicit rules, deterministic matching, default deny.
3. **Enforcement interface** — a small API that integrations call before tool execution.
4. **Approval workflow** — action-bound, expiring, single-use approvals.
5. **Audit layer** — structured decision events and integrity verification.
6. **Integrations** — MCP first, then selected agent frameworks and policy engines.

## Quick start

The package is under active development. Installation instructions will be published with the first tagged release.

## Development

Requires Python 3.11 or newer.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
pytest
```

## Security

Please read [SECURITY.md](SECURITY.md) before reporting a vulnerability. The initial [threat model](docs/THREAT_MODEL.md) documents the intended security boundary and known limitations.

## Roadmap

See [ROADMAP.md](ROADMAP.md) for milestones and [CONTRIBUTING.md](CONTRIBUTING.md) for contribution guidelines.

## Project principles

- Never treat an LLM response as an authorization decision.
- Never silently broaden an agent's permissions.
- Bind approvals to the exact action being approved.
- Make security claims proportional to tested guarantees.
- Clearly distinguish planned functionality from implemented functionality.

## License

MIT. See [LICENSE](LICENSE).
