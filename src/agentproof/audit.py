"""In-process audit events with a verifiable SHA-256 hash chain."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime

from agentproof.models import Decision, ToolAction

GENESIS_HASH = "0" * 64


@dataclass(frozen=True, slots=True)
class AuditEvent:
    sequence: int
    timestamp: str
    agent: str
    principal_id: str
    action: str
    resource: str
    decision: str
    reason: str
    matched_rule_ids: tuple[str, ...]
    previous_hash: str
    event_hash: str


class AuditLog:
    """Hash chaining detects partial modification against a trusted checkpoint.

    It is not tamper-proof storage: an attacker able to rewrite the complete log
    can recompute the chain.
    """

    def __init__(self) -> None:
        self._events: list[AuditEvent] = []

    @property
    def events(self) -> tuple[AuditEvent, ...]:
        return tuple(self._events)

    def append(self, request: ToolAction, decision: Decision) -> AuditEvent:
        sequence = len(self._events) + 1
        timestamp = datetime.now(UTC).isoformat()
        agent = request.agent
        principal_id = request.principal.id
        action = request.action
        resource = request.resource
        decision_value = decision.status.value
        reason = decision.reason
        matched_rule_ids = decision.matched_rule_ids
        previous_hash = self._events[-1].event_hash if self._events else GENESIS_HASH
        payload = {
            "sequence": sequence,
            "timestamp": timestamp,
            "agent": agent,
            "principal_id": principal_id,
            "action": action,
            "resource": resource,
            "decision": decision_value,
            "reason": reason,
            "matched_rule_ids": list(matched_rule_ids),
            "previous_hash": previous_hash,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        event_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        event = AuditEvent(
            sequence=sequence,
            timestamp=timestamp,
            agent=agent,
            principal_id=principal_id,
            action=action,
            resource=resource,
            decision=decision_value,
            reason=reason,
            matched_rule_ids=matched_rule_ids,
            previous_hash=previous_hash,
            event_hash=event_hash,
        )
        self._events.append(event)
        return event

    def verify(self) -> bool:
        previous_hash = GENESIS_HASH
        for expected_sequence, event in enumerate(self._events, start=1):
            if event.sequence != expected_sequence or event.previous_hash != previous_hash:
                return False
            payload = {
                "sequence": event.sequence,
                "timestamp": event.timestamp,
                "agent": event.agent,
                "principal_id": event.principal_id,
                "action": event.action,
                "resource": event.resource,
                "decision": event.decision,
                "reason": event.reason,
                "matched_rule_ids": list(event.matched_rule_ids),
                "previous_hash": event.previous_hash,
            }
            canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
            expected_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if event.event_hash != expected_hash:
                return False
            previous_hash = event.event_hash
        return True
