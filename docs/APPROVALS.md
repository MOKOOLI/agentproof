# Action-bound approvals

AgentProof's approval primitives create a short-lived, single-use capability for one exact tool action and one policy version.

## Security properties

The action digest uses canonical JSON and SHA-256. It includes the agent, principal identifier and sorted roles, action, resource, request ID, full action context, and policy version. The opaque token is generated with Python's cryptographically secure secrets module. Only its SHA-256 digest is stored.

A failed match (wrong action or policy version) does not consume the token, allowing the legitimate request to complete. An expired token is marked consumed.

## Storage backends

### In-memory

The default `InMemoryApprovalStore` is thread-safe within one process, but loses state on restart and does not coordinate across workers or hosts.

### SQLite

For durable single-host deployments, use a file-backed SQLite store:

~~~python
from agentproof import ApprovalManager
from agentproof.sqlite_store import SQLiteApprovalStore

approvals = ApprovalManager(
    store=SQLiteApprovalStore("/var/lib/agentproof/approvals.sqlite3")
)
~~~

The store uses a database transaction with `BEGIN IMMEDIATE` for consumption. This serializes competing consumers that share the same SQLite database and ensures that only one can consume a grant. Token digests—not raw bearer tokens—are stored. Expired grants are marked consumed; mismatched action or policy versions do not consume the grant.

SQLite is appropriate for a single host or a reliable local volume. It is not a distributed database, and a network filesystem must not be assumed to provide safe SQLite locking. For multi-host deployments, use the optional PostgreSQL adapter. Install `agentproof[postgres]`, provision a PostgreSQL database, and configure a secure DSN through your secret manager:

~~~python
import os
from agentproof import ApprovalManager, PostgresApprovalStore

approvals = ApprovalManager(
    store=PostgresApprovalStore(dsn=os.environ["AGENTPROOF_DATABASE_URL"])
)
~~~

The adapter locks the matching grant row with `SELECT ... FOR UPDATE` inside a transaction before checking expiry/action/policy and marking it consumed. This coordinates independent application workers connected to the same PostgreSQL primary. Configure TLS, least-privilege credentials, backups, and connection pooling at the host-application layer. The adapter creates its table automatically; use a distinct table name for isolated test environments. The CI suite runs integration tests against PostgreSQL 17.

## Example approval flow

The application must first evaluate the action using its current policy. A trusted approval service must authenticate the human, authorize that person to approve this action, and only then call `approve`. Never treat a client-supplied `approved_by` string as proof of identity.

~~~python
from agentproof import ApprovalManager, DecisionStatus, Policy, ToolAction
from agentproof.sqlite_store import SQLiteApprovalStore

request = ToolAction(...)
engine = ...
decision = engine.authorize(request)

if decision.status is DecisionStatus.REQUIRE_APPROVAL:
    # approved_by must come from the trusted authentication context,
    # never from a model argument or an untrusted request body.
    approvals = ApprovalManager(
        store=SQLiteApprovalStore("/var/lib/agentproof/approvals.sqlite3")
    )
    grant = approvals.approve(
        request,
        policy_version="policy-v7",
        approved_by=verified_approver.subject,
        ttl_seconds=300,
    )

    # After approval, consume the exact grant before execution.
    receipt = approvals.consume(
        grant.token,
        request,
        policy_version="policy-v7",
    )
    if receipt is None:
        raise PermissionError("Approval is invalid, expired, or already used")
~~~

The caller must re-evaluate the current policy immediately before execution and ensure the policy version still matches. Consuming a grant alone does not execute or authorize a tool.

## Important limitations

- SQLite provides durable, same-host coordination; it is not a multi-host distributed store. PostgreSQL coordination assumes all workers use the same authoritative database and transaction semantics.
- The caller is responsible for authenticating the approver and authorizing who may approve which actions.
- The caller must re-evaluate the current policy immediately before execution.
- The SDK does not execute tools and does not ensure every tool path is mediated.
- The default receipt is an in-process data object. An optional Ed25519 wrapper is available for independently verifiable consumed-approval evidence; see SIGNED_RECEIPTS.md.
- Principal and agent identifiers are input data; this module does not authenticate them.

Treat this as an experimental SDK primitive, not a production security boundary.
