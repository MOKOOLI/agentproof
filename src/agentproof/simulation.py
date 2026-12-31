"""Side-effect-free policy comparison and regression simulation."""
from __future__ import annotations

from dataclasses import dataclass

from agentproof.engine import evaluate_policy
from agentproof.models import Decision, DecisionStatus, ToolAction
from agentproof.policy import Policy


@dataclass(frozen=True, slots=True)
class PolicyChange:
    """Old and proposed decisions for one representative action."""

    action: ToolAction
    previous: Decision
    proposed: Decision

    @property
    def status_changed(self) -> bool:
        return self.previous.status is not self.proposed.status

    @property
    def newly_allowed(self) -> bool:
        return (
            self.previous.status is not DecisionStatus.ALLOW
            and self.proposed.status is DecisionStatus.ALLOW
        )

    @property
    def newly_denied(self) -> bool:
        return (
            self.previous.status is not DecisionStatus.DENY
            and self.proposed.status is DecisionStatus.DENY
        )

    @property
    def approval_requirement_changed(self) -> bool:
        return (
            self.previous.status is DecisionStatus.REQUIRE_APPROVAL
        ) != (
            self.proposed.status is DecisionStatus.REQUIRE_APPROVAL
        )


@dataclass(frozen=True, slots=True)
class PolicySimulationReport:
    """Deterministic comparison results for a supplied action corpus."""

    changes: tuple[PolicyChange, ...]

    @property
    def status_changes(self) -> tuple[PolicyChange, ...]:
        return tuple(change for change in self.changes if change.status_changed)

    @property
    def newly_allowed(self) -> tuple[PolicyChange, ...]:
        return tuple(change for change in self.changes if change.newly_allowed)

    @property
    def newly_denied(self) -> tuple[PolicyChange, ...]:
        return tuple(change for change in self.changes if change.newly_denied)

    @property
    def approval_requirement_changes(self) -> tuple[PolicyChange, ...]:
        return tuple(
            change for change in self.changes
            if change.approval_requirement_changed
        )


def simulate_policy_change(
    previous_policy: Policy,
    proposed_policy: Policy,
    actions: tuple[ToolAction, ...] | list[ToolAction],
) -> PolicySimulationReport:
    """Compare two policies against the same explicit action corpus.

    The function does not mutate either policy, append audit events, execute
    tools, or infer coverage beyond the actions supplied by the caller.
    """
    changes = tuple(
        PolicyChange(
            action=action,
            previous=evaluate_policy(previous_policy, action),
            proposed=evaluate_policy(proposed_policy, action),
        )
        for action in actions
    )
    return PolicySimulationReport(changes=changes)
