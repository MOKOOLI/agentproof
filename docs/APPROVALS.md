# Action-bound approvals

AgentProof's approval primitives create a short-lived, single-use capability for one exact tool action and one policy version.

## Security properties in this prototype

The action digest uses canonical JSON and SHA-256. It includes:

- Agent identifier
- Principal identifier and sorted role set
- Action and resource
- Request ID
- Full action context
- Policy version

The opaque token is generated with Python's cryptographically secure secrets module. Only its SHA-256 digest is stored. Consumption is protected by a process-local lock, so concurrent calls against one InMemoryApprovalStore instance can consume a token only once.

A failed match (wrong action or policy version) does not consume the token, allowing the legitimate request to complete. An expired token is marked consumed.

## Example flow

The application must first evaluate the action using its current policy. A trusted approval service must authenticate the human and obtain an explicit approval before it calls approve.

~~~python
from agentproof import (
    AgentProof,
    ApprovalManager,
    DecisionStatus,
    Policy,
    Principal,
    ToolAction,
)

request = ToolAction(
    agent="billing-agent",
    principal=Principal("user-42", ("billing",)),
    action="invoice.refund",
    resource="invoice:9001",
    context={"amount": 125, "currency": "USD"},
    request_id="req-abc",
)

engine = AgentProof(Policy.from_yaml("examples/policy.yaml"))
decision = engine.authorize(request)

if decision.status is DecisionStatus.DENY:
    raise PermissionError(decision.reason)

if decision.status is DecisionStatus.REQUIRE_APPROVAL:
    # This call belongs behind an authenticated human-approval workflow.
    approvals = ApprovalManager()
    grant = approvals.approve(
        request,
        policy_version="policy-v7",
        approved_by="authenticated-admin-id",
        ttl_seconds=300,
    )

    # Return the opaque token to the trusted workflow. Do not execute yet.
    # After the human approves and the workflow presents the token:
    receipt = approvals.consume(
        grant.token,
        request,
        policy_version="policy-v7",
    )
    if receipt is None:
        raise PermissionError("Approval is invalid, expired, or already used")

# The integration may execute only after its own final policy check and
# only for the exact request whose approval was consumed.
~~~

The example illustrates the primitive, not a complete production workflow. In particular, do not treat a client-supplied approved_by string as proof of identity.

## Important limitations

- InMemoryApprovalStore is single-process and loses state on restart. It does not prevent replay across multiple workers or hosts.
- Production use requires a shared durable store with atomic compare-and-set or transactional consume semantics.
- The caller is responsible for authenticating the approver and authorizing who may approve which actions.
- The caller must re-evaluate the current policy immediately before execution and ensure the policy version still matches.
- The SDK does not execute tools and does not ensure every tool path is mediated.
- The receipt is an in-process data object, not a signed, independently verifiable artifact.
- Principal and agent identifiers are input data; this module does not authenticate them.

Until those boundaries are addressed by an integration and durable backend, treat this as an experimental SDK primitive, not a security boundary.
