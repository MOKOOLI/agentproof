"""Manifest permission ceiling layered over tenant authorization policy."""
from __future__ import annotations

from agentproof.engine import AgentProof
from agentproof.manifest import AgentManifest
from agentproof.models import Decision, DecisionStatus, ToolAction


class ManifestBoundAgentProof(AgentProof):
    """Require both the immutable manifest ceiling and tenant policy to allow.

    The manifest is a hard upper bound: tenant policy can further restrict an
    agent, but cannot grant an action or domain absent from its pinned manifest.
    """

    def __init__(self, policy: object, manifest: AgentManifest) -> None:
        from agentproof.policy import Policy

        if not isinstance(policy, Policy):
            raise TypeError("tenant policy must be a Policy instance")
        super().__init__(policy)
        self.manifest_slug = manifest.slug
        self.manifest_version = manifest.version
        self.manifest_digest = manifest.content_digest()
        self.allowed_actions = frozenset(manifest.permissions.actions)
        self.allowed_domains = frozenset(manifest.permissions.domains)

    def authorize(self, request: ToolAction) -> Decision:
        if (
            request.action not in self.allowed_actions
            or request.resource not in self.allowed_domains
        ):
            decision = Decision(
                DecisionStatus.DENY,
                "The pinned agent manifest does not grant this action or exact domain.",
            )
            self.audit_log.append(request, decision)
            return decision
        return super().authorize(request)
