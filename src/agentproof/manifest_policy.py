"""Manifest permission ceiling layered over tenant policy.

Tenant policy may further restrict a published agent, but it can never grant
an action or hostname that the immutable, consented manifest did not declare.
This is a browser-oriented boundary: resources are exact lowercase hostnames.
"""
from __future__ import annotations

from agentproof.audit import AuditLog
from agentproof.engine import AgentProof
from agentproof.manifest import AgentManifest
from agentproof.models import Decision, DecisionStatus, ToolAction
from agentproof.policy import Policy


class ManifestBoundAgentProof(AgentProof):
    """Apply the intersection of manifest permissions and tenant policy."""

    def __init__(
        self,
        policy: Policy,
        manifest: AgentManifest,
        *,
        audit_log: AuditLog | None = None,
    ) -> None:
        if not isinstance(policy, Policy):
            raise TypeError("policy must be a Policy")
        if not isinstance(manifest, AgentManifest):
            raise TypeError("manifest must be a validated AgentManifest")
        super().__init__(policy, audit_log=audit_log)
        self.manifest_slug = manifest.slug
        self.manifest_version = manifest.version
        self.manifest_digest = manifest.content_digest()
        self.allowed_actions = frozenset(manifest.permissions.actions)
        self.allowed_domains = frozenset(manifest.permissions.domains)

    def authorize(self, request: ToolAction) -> Decision:
        """Deny undeclared capabilities before consulting tenant policy."""
        if request.action not in self.allowed_actions:
            decision = Decision(
                DecisionStatus.DENY,
                "The action is outside the agent manifest permission ceiling.",
            )
        elif (
            not isinstance(request.resource, str)
            or request.resource != request.resource.lower()
            or request.resource not in self.allowed_domains
        ):
            decision = Decision(
                DecisionStatus.DENY,
                "The resource is outside the agent manifest exact-domain permission ceiling.",
            )
        else:
            decision = super().authorize(request)
            return decision
        self.audit_log.append(request, decision)
        return decision
