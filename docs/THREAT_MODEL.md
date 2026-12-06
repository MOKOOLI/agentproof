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
4. The OAuth token verifier is a trusted identity boundary. It must validate token signature/introspection, issuer, expiry, audience/resource, and claim provenance.
5. Approval services and approvers are separate trust domains; the initial SDK does not implement them.
6. Hash-chained audit storage is not inherently trusted or tamper-proof.

## Threats in scope
- Prompt injection inducing unauthorized tool calls.
- Confused-deputy behavior and over-privileged tools.
- Over-broad wildcard rules.
- Conflicting allow/deny rules and rule-order ambiguity.
- Approval reuse, expiry bypass, or approval of a different action.
- Forged or confused principal/agent identity.
- Token audience, issuer, expiry, or revocation validation failures.
- Audit event modification or deletion.
- Missing enforcement in an integration path.

## Initial mitigations
- Deterministic policy evaluation independent of model output.
- Default deny when no allow rule matches.
- Explicit deny takes precedence over allow and approval.
- Match on agent, principal, action, resource, and optional roles.
- OAuth identity mapping accepts only verifier-produced access-token claims; subjects are namespaced by issuer.
- OAuth client ID, subject, agent ID, scopes, and application roles remain distinct.
- Hash-chained audit events and tests for policy precedence and audit mutation.

## Out of scope
- Implementing an identity provider, login page, OAuth token issuance, or turnkey JWT/JWKS/introspection verifier.
- Sandboxing arbitrary tool code.
- Preventing a malicious host process from bypassing the SDK.
- Secure remote policy distribution.
- Production key management, signed approvals, durable audit storage.
- Host, Python runtime, or operating-system compromise.

## Critical deployment requirements
Every relevant tool execution path must be mediated by an enforcement point that cannot be bypassed. Integrators must not expose an alternate direct tool path.
For Streamable HTTP, configure the MCP OAuth resource-server layer and a real verifier. Do not rely on arbitrary headers, model-supplied identity arguments, or OAuth client ID as proof of the human principal.
The SDK's stdio and in-memory transports do not provide HTTP bearer authentication; their security boundary is the process/host.

## Open questions
- How should identity claims be authenticated and delegated across agent runtimes?
- How should human approvers be authenticated independently from the requester?
- What canonical action representation should approval signatures bind to?
- Which durable audit backend and external checkpointing strategy should be supported?
- How should policy updates be versioned, reviewed, and rolled back?
