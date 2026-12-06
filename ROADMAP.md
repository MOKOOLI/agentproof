# Roadmap

This roadmap describes intended work, not completed functionality.

## 0.1 — Authorization core
- [x] Typed action, principal, and decision models
- [x] Deterministic policy matching
- [x] Default-deny behavior
- [x] Deny-overrides precedence
- [x] In-process audit events with hash-chain verification
- [ ] CI validation and published test results
- [ ] First developer feedback

## 0.2 — Approval primitives
- [ ] Canonical action serialization and stable action digest
- [ ] Expiring, single-use approval tokens
- [ ] Approval state machine and replay tests
- [ ] Separate approval decision from tool execution

## 0.3 — Integration layer
- [ ] MCP server/tool middleware example
- [ ] Framework-neutral adapter protocol
- [ ] Integration tests with a local MCP server
- [ ] OPA integration

## 0.4 — Audit and operations
- [ ] Durable audit backend interface
- [ ] External checkpoints and export format
- [ ] Policy version metadata
- [ ] Structured security events

## 0.5 — Developer experience
- [ ] CLI for policy validation and decision simulation
- [ ] More examples and integration guides
- [ ] Security test corpus
- [ ] Documentation site

No feature is complete until it has tests, documentation, and a clearly stated security boundary.
