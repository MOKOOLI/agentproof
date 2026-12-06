# Roadmap

This roadmap describes intended work, not completed functionality.

## 0.1 — Authorization core
- [x] Typed action, principal, and decision models
- [x] Deterministic policy matching
- [x] Default-deny behavior and deny-overrides
- [x] In-process hash-chained audit events
- [x] CI validation on Python 3.11, Python 3.12, and Python 3.13

## 0.2 — Approval primitives and enforcement
- [x] Canonical action digest bound to identity, action, context, request, and policy version
- [x] Expiring, single-use approval tokens
- [x] Framework-neutral fail-closed execution guard
- [x] MCP server demo and OAuth resource-server integration
- [x] SQLite durable store with transactional single-use consumption on one host
- [x] Authenticated approver integration hooks with fail-closed identity and action authorization callbacks
- [x] Signed, portable approval receipts (Ed25519; issuer/key ID, canonical payload, verifier and key-rotation registry support)
- [x] PostgreSQL store for multi-host deployments (optional psycopg 3 adapter with transactional row locking and CI integration tests)
- [ ] Approval UI and SSO/MFA integration examples

## 0.3 — Policy safety and integration layer
- [x] Side-effect-free policy comparison against caller-supplied action corpus
- [ ] Versioned policy corpus and CI regression gates
- [ ] MCP integration for existing servers beyond the standalone example
- [ ] OPA integration
- [ ] Re-authorize against current policy immediately before execution
- [x] Structured execution outcome evidence record with explicit host trust boundary

## 0.4 — Audit and operations
- [ ] Durable audit backend
- [ ] External checkpoints and export format
- [x] Structured execution evidence schema (caller-emitted; not remote attestation)
- [ ] Durable signed execution evidence and independently managed audit persistence

## 0.5 — Developer experience
- [ ] CLI for policy validation and decision simulation
- [ ] Security test corpus and policy regression tests
- [ ] Documentation site
- [ ] External developer feedback

No feature is complete until it has tests, documentation, and a clearly stated security boundary.
