# Roadmap

This roadmap describes intended work, not completed functionality.

## 0.1 — Authorization core
- [x] Typed action, principal, and decision models
- [x] Deterministic policy matching
- [x] Default-deny behavior
- [x] Deny-overrides precedence
- [x] In-process audit events with hash-chain verification
- [x] CI validation on Python 3.11, 3.12, and 3.13
- [ ] First developer feedback

## 0.2 — Approval primitives and enforcement
- [x] Canonical action serialization and stable SHA-256 action digest
- [x] Expiring, single-use approval tokens
- [x] Bind approvals to agent, principal, roles, action, resource, context, request ID, and policy version
- [x] Replay and concurrent-consumption tests for the in-memory store
- [x] Framework-neutral fail-closed execution guard
- [x] Prove DENY and REQUIRE_APPROVAL never invoke the executor
- [x] MCP SDK v2 demo with an allowed read and approval-held delete
- [x] MCP OAuth resource-server integration with verifier-injected identity
- [x] Issuer-namespaced subject, trusted agent claim, roles, and OAuth client separation
- [ ] Durable store with atomic cross-process consumption
- [ ] Authenticated human approver identity and approval workflow
- [ ] Signed, portable approval receipts

## 0.3 — Integration layer
- [ ] Framework-neutral adapter protocol
- [ ] MCP middleware for existing servers (beyond the standalone example)
- [x] MCP authenticated server factory using the official SDK resource-server layer
- [ ] OPA integration
- [ ] Re-authorize against current policy immediately before execution

## 0.4 — Audit and operations
- [ ] Durable audit backend interface
- [ ] External checkpoints and export format
- [ ] Policy version metadata in decisions
- [ ] Structured security events

## 0.5 — Developer experience
- [ ] CLI for policy validation and decision simulation
- [ ] More examples and integration guides
- [ ] Security test corpus
- [ ] Documentation site

No feature is complete until it has tests, documentation, and a clearly stated security boundary.
