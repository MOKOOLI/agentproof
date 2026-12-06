"""Authorization engine: evaluates a tool action without executing it."""
from __future__ import annotations

from agentproof.audit import AuditLog
from agentproof.models import Decision, DecisionStatus, ToolAction
from agentproof.policy import Policy, RuleEffect


def evaluate_policy(policy: Policy, request: ToolAction) -> Decision:
    """Evaluate a policy without writing to an audit log or executing a tool."""
    matches = tuple(rule for rule in policy.rules if rule.matches(request))
    matched_ids = tuple(rule.id for rule in matches)
    if any(rule.effect is RuleEffect.DENY for rule in matches):
        return Decision(
            DecisionStatus.DENY,
            "An applicable policy rule explicitly denies this action.",
            matched_ids,
        )
    if any(rule.effect is RuleEffect.REQUIRE_APPROVAL for rule in matches):
        return Decision(
            DecisionStatus.REQUIRE_APPROVAL,
            "An applicable policy rule requires human approval.",
            matched_ids,
            True,
        )
    if any(rule.effect is RuleEffect.ALLOW for rule in matches):
        return Decision(
            DecisionStatus.ALLOW,
            "An applicable policy rule explicitly allows this action.",
            matched_ids,
        )
    return Decision(
        DecisionStatus.DENY,
        "No applicable allow rule; default deny.",
    )


class AgentProof:
    """Evaluate every tool action before the integration executes it.

    This class does not execute tools or implement a remote approval service.
    REQUIRE_APPROVAL is a hold decision for the caller to handle.
    """

    def __init__(self, policy: Policy, *, audit_log: AuditLog | None = None) -> None:
        self.policy = policy
        self.audit_log = audit_log if audit_log is not None else AuditLog()

    def authorize(self, request: ToolAction) -> Decision:
        decision = evaluate_policy(self.policy, request)
        self.audit_log.append(request, decision)
        return decision
