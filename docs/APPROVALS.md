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

SQLite is appropriate for a single host or a reliable local volume. It is not a distributed database, and a network filesystem must not be assumed to provide safe SQLite locking. Multi-host deployments should implement the `ApprovalStore` contract using a database with atomic conditional updates/transactions, such as PostgreSQL.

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

- SQLite provides durable, same-host coordination; it is not a multi-host distributed store.
- The caller is responsible for authenticating the approver and authorizing who may approve which actions.
- The caller must re-evaluate the current policy immediately before execution.
- The SDK does not execute tools and does not ensure every tool path is mediated.
- The receipt is an in-process data object, not a signed, independently verifiable artifact.
- Principal and agent identifiers are input data; this module does not authenticate them.

Treat this as an experimental SDK primitive, not a production security boundary.
