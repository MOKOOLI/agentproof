"""Typed domain models for the authorization core."""
from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

class DecisionStatus(StrEnum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"

@dataclass(frozen=True, slots=True)
class Principal:
    id: str
    roles: tuple[str, ...] = ()
    def __post_init__(self) -> None:
        if not self.id or not self.id.strip():
            raise ValueError("principal id must be a non-empty string")

@dataclass(frozen=True, slots=True)
class ToolAction:
    agent: str
    principal: Principal
    action: str
    resource: str
    context: dict[str, Any] = field(default_factory=dict)
    request_id: str | None = None
    def __post_init__(self) -> None:
        for name in ("agent", "action", "resource"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")

@dataclass(frozen=True, slots=True)
class Decision:
    status: DecisionStatus
    reason: str
    matched_rule_ids: tuple[str, ...] = ()
    approval_required: bool = False
    evaluated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    @property
    def allowed(self) -> bool:
        return self.status is DecisionStatus.ALLOW
    @property
    def requires_approval(self) -> bool:
        return self.status is DecisionStatus.REQUIRE_APPROVAL
    @property
    def denied(self) -> bool:
        return self.status is DecisionStatus.DENY
