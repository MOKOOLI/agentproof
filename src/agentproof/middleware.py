"""Framework-neutral enforcement boundary for agent tool execution."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from agentproof.engine import AgentProof
from agentproof.models import Decision, DecisionStatus, ToolAction

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class EnforcementResult(Generic[T]):
    """Outcome of evaluating a proposed tool call."""

    decision: Decision
    executed: bool
    output: T | None = None


def authorize_and_execute(
    engine: AgentProof,
    action: ToolAction,
    executor: Callable[[ToolAction], T],
) -> EnforcementResult[T]:
    """Execute an application-owned tool only after an ALLOW decision.

    DENY and REQUIRE_APPROVAL are fail-closed. This function does not
    implement human approval or authenticate the action's principal.
    Executor exceptions intentionally propagate to the caller.
    """
    decision = engine.authorize(action)
    if decision.status is not DecisionStatus.ALLOW:
        return EnforcementResult(decision=decision, executed=False)

    output = executor(action)
    return EnforcementResult(decision=decision, executed=True, output=output)
