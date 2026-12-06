# AgentProof Threat Model — Initial

**Status:** Working document for early development, not a security certification.

## Objective
Prevent an AI agent from causing a tool operation to execute unless an independent policy evaluation explicitly permits that exact operation or an external approval workflow has approved it.

## Assets
Tool access; principal identity and delegated authority; policy integrity; approval decisions; audit events and integrity checkpoints; integration credentials.

## Trust boundaries
1. Agent/model output is untrusted input.
2. Tool adapters are enforcement points and must authorize before execution.
3. Policy files are trusted administrative configuration.
4. Approval services and approvers are separate trust domains; the initial SDK does not implement them.
5. Hash-chained audit storage is not inherently trusted or tamper-proof.

## Threats in scope
- Prompt injection inducing unauthorized tool calls.
- Confused-deputy behavior and over-privileged tools.
- Over-broad wildcard rules.
- Conflicting allow/deny rules and rule-order ambiguity.
- Approval reuse, expiry bypass, or approval of a different action (planned subsystem).
- Audit event modification or deletion.
- Missing enforcement in an integration path.

## Initial mitigations
- Deterministic policy evaluation independent of model output.
- Default deny when no allow rule matches.
- Explicit deny takes precedence over allow and approval.
- Match on agent, principal, action, resource, and optional roles.
- Hash-chained audit events and tests for policy precedence and audit mutation.

## Out of scope
- Authenticating a principal or proving agent identity.
- Sandboxing arbitrary tool code.
- Preventing a malicious host process from bypassing the SDK.
- Secure remote policy distribution.
- Production key management, signed approvals, durable audit storage.
- Host, Python runtime, or operating-system compromise.

## Critical deployment requirement
Every relevant tool execution path must be mediated by an enforcement point that cannot be bypassed. Integrators must not expose an alternate direct tool path.

## Open questions
- How should identity claims be authenticated and delegated?
- What canonical action representation should approval signatures bind to?
- Which durable audit backend and external checkpointing strategy should be supported?
- How should policy updates be versioned, reviewed, and rolled back?
