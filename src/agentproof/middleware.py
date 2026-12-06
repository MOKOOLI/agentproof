"""Framework-neutral enforcement boundary for agent tool execution."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Generic, TypeVar

from agentproof.engine import AgentProof
from agentproof.models import Decision, DecisionStatus, ToolAction

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class EnforcementResult(Generic[T]):
    """Outcome of evaluating a proposed tool call.

    Output is populated only when executed is true. An executor may
    legitimately return None, so callers must use the explicit executed flag.
    """

    decision: Decision
    executed: bool
    output: T | None = None


def authorize_and_execute(
    engine: AgentProof,
    action: ToolAction,
    executor: Callable[[ToolAction], T],
) -> EnforcementResult[T]:
    """Authorize immediately before invoking an application-owned executor.

    DENY and REQUIRE_APPROVAL are both fail-closed: the executor is never
    called. This function does not implement a human approval workflow.
    Exceptions raised by the executor are intentionally propagated.
    """
    decision = engine.authorize(action)
    if decision.status is not DecisionStatus.ALLOW:
        return EnforcementResult(decision=decision, executed=False)

    output = executor(action)
    return EnforcementResult(decision=decision, executed=True, output=output)
