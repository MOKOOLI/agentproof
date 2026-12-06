"""Structured evidence records for outcomes reported by trusted tool wrappers.

These records document a wrapper's assertion about an execution attempt. They
are not remote attestation and cannot independently prove a downstream side
effect occurred.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from agentproof.approvals import action_digest
from agentproof.models import DecisionStatus, ToolAction

_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class ExecutionEvidence:
    """A normalized, action-bound record emitted after a mediated attempt."""

    schema: str
    event_id: str
    action_digest: str
    policy_version: str
    decision: str
    outcome: str
    executor_id: str
    started_at: str
    completed_at: str
    result_digest: str | None
    error_type: str | None

    def to_dict(self) -> dict[str, str | None]:
        """Return a JSON-compatible representation."""
        return asdict(self)


def create_execution_evidence(
    action: ToolAction,
    *,
    policy_version: str,
    decision: DecisionStatus,
    outcome: str,
    executor_id: str,
    started_at: datetime,
    completed_at: datetime,
    result_digest: str | None = None,
    error_type: str | None = None,
) -> ExecutionEvidence:
    """Create evidence after a trusted wrapper observes an execution outcome.

    The caller is responsible for invoking this only after its executor has
    actually returned or raised. AgentProof cannot verify external side effects.
    """
    if decision is not DecisionStatus.ALLOW:
        raise ValueError("execution evidence requires an ALLOW decision")
    if not isinstance(outcome, str) or outcome not in {"succeeded", "failed"}:
        raise ValueError("outcome must be 'succeeded' or 'failed'")
    if not isinstance(executor_id, str) or not executor_id.strip():
        raise ValueError("executor_id must be a non-empty string")
    for name, value in (("started_at", started_at), ("completed_at", completed_at)):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{name} must be timezone-aware")
    if completed_at < started_at:
        raise ValueError("completed_at must not precede started_at")
    if outcome == "succeeded":
        if error_type is not None:
            raise ValueError("error_type is only valid for failed executions")
    else:
        if not isinstance(error_type, str) or not error_type.strip():
            raise ValueError("failed executions require a non-empty error_type")
        if result_digest is not None:
            raise ValueError("failed executions cannot include result_digest")
    if result_digest is not None and (
        not isinstance(result_digest, str) or not _DIGEST_RE.fullmatch(result_digest)
    ):
        raise ValueError("result_digest must be a lowercase SHA-256 hex digest")

    return ExecutionEvidence(
        schema="agentproof.execution.v1",
        event_id=str(uuid.uuid4()),
        action_digest=action_digest(action, policy_version),
        policy_version=policy_version,
        decision=decision.value,
        outcome=outcome,
        executor_id=executor_id,
        started_at=started_at.astimezone(UTC).isoformat(),
        completed_at=completed_at.astimezone(UTC).isoformat(),
        result_digest=result_digest,
        error_type=error_type,
    )
