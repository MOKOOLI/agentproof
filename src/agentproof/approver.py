"""Trusted human-approver workflow for action-bound approvals.

Authentication and authorization are delegated to host-application callbacks.
The identity is resolved from trusted authentication context, never from an
agent/tool argument or a caller-provided approver identifier.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from agentproof.approvals import ApprovalGrant, ApprovalManager
from agentproof.models import Decision, DecisionStatus, ToolAction


@dataclass(frozen=True, slots=True)
class ApproverIdentity:
    """Identity returned by the host's verified authentication layer."""

    issuer: str
    subject: str
    roles: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.issuer, str) or not self.issuer.strip():
            raise ValueError("approver issuer must be a non-empty string")
        if not isinstance(self.subject, str) or not self.subject.strip():
            raise ValueError("approver subject must be a non-empty string")
        if any(not isinstance(role, str) or not role.strip() for role in self.roles):
            raise ValueError("approver roles must contain non-empty strings")

    @property
    def qualified_subject(self) -> str:
        """Namespace the subject to prevent collisions between identity providers."""
        return f"{self.issuer}::{self.subject}"


IdentityResolver = Callable[[object], ApproverIdentity | None]
ApprovalAuthorizer = Callable[[ApproverIdentity, ToolAction], bool]


class AuthenticatedApprovalService:
    """Issue approvals only after trusted identity resolution and authorization.

    The host application supplies:
    - an identity resolver that validates its authentication context/session;
    - an authorization callback that decides whether that identity may approve
      this exact action.

    These callbacks are security-critical trust boundaries. Do not implement
    them by reading model arguments, arbitrary headers, or unverified claims.
    """

    def __init__(
        self,
        manager: ApprovalManager,
        *,
        identity_resolver: IdentityResolver,
        authorize_approver: ApprovalAuthorizer,
    ) -> None:
        self.manager = manager
        self.identity_resolver = identity_resolver
        self.authorize_approver = authorize_approver

    def approve(
        self,
        action: ToolAction,
        decision: Decision,
        *,
        policy_version: str,
        authentication_context: object,
        ttl_seconds: int | float = 300,
        now: datetime | None = None,
    ) -> ApprovalGrant:
        """Resolve an authenticated human and issue a grant for an approval decision."""
        if decision.status is not DecisionStatus.REQUIRE_APPROVAL:
            raise PermissionError("only actions requiring approval may be approved")

        identity = self.identity_resolver(authentication_context)
        if identity is None:
            raise PermissionError("a verified human approver identity is required")
        if not isinstance(identity, ApproverIdentity):
            raise TypeError("identity_resolver must return ApproverIdentity or None")

        if not self.authorize_approver(identity, action):
            raise PermissionError("this identity is not authorized to approve the action")

        return self.manager.approve(
            action,
            policy_version=policy_version,
            approved_by=identity.qualified_subject,
            ttl_seconds=ttl_seconds,
            now=now,
        )
