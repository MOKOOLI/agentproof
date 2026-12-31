# Authenticated human approval

AgentProof can issue an action-bound approval grant through `AuthenticatedApprovalService`. The service deliberately does not implement login, session management, OAuth, SSO, or role provisioning. The host application must supply trusted identity-resolution and authorization callbacks.

## Example

~~~python
from agentproof import (
    ApprovalManager,
    AuthenticatedApprovalService,
    ApproverIdentity,
)
from agentproof.sqlite_store import SQLiteApprovalStore

def resolve_verified_identity(session_context):
    # Replace with your identity provider's verified server-side session lookup.
    # Do not parse a model argument or trust a caller-supplied user ID.
    claims = identity_provider.validate_session(session_context)
    if claims is None:
        return None
    return ApproverIdentity(
        issuer=claims.issuer,
        subject=claims.subject,
        roles=tuple(claims.roles),
    )

def may_approve(identity, action):
    return (
        "security-approver" in identity.roles
        and action.action in {"payment.refund", "document.delete"}
    )

approval_service = AuthenticatedApprovalService(
    ApprovalManager(
        store=SQLiteApprovalStore("/var/lib/agentproof/approvals.sqlite3")
    ),
    identity_resolver=resolve_verified_identity,
    authorize_approver=may_approve,
)

grant = approval_service.approve(
    action,
    current_policy_decision,
    policy_version="payments-v4",
    authentication_context=verified_server_side_session,
    ttl_seconds=180,
)
~~~

The example's `identity_provider` is illustrative; AgentProof does not ship an identity provider. The resolver must validate a server-side session or cryptographically verified identity token, including issuer, audience, expiry, and intended use as appropriate for the host system.

## Security contract

- Only a `REQUIRE_APPROVAL` decision can enter this approval path.
- The identity resolver is the sole source of the approver identity.
- The authorization callback evaluates the verified identity against the exact action.
- The stored approver identifier is issuer-namespaced to avoid subject collisions across identity providers.
- A missing identity, unrecognized identity object, or denied authorization fails closed.
- The service never accepts `approved_by` from the agent or model arguments.
- The grant remains bound to the exact action and policy version by `ApprovalManager`.

## What this does not prove

- The callbacks are trusted application code and must be implemented and reviewed securely.
- The service does not provide an HTTP approval endpoint, login UI, SSO integration, MFA, or identity lifecycle.
- The host must prevent CSRF and protect session cookies/tokens if it exposes a browser-based approval workflow.
- A grant is not permission to skip policy evaluation. Re-evaluate the current policy immediately before execution.
- Signed receipts and multi-host PostgreSQL storage remain separate roadmap items.

This is an integration primitive, not a complete enterprise approval product or production security certification.
