"""Deterministic policy matching with explicit default-deny semantics."""
from __future__ import annotations
from dataclasses import dataclass, field
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
import yaml
from agentproof.models import ToolAction

class RuleEffect(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"

@dataclass(frozen=True, slots=True)
class PolicyRule:
    id: str
    effect: RuleEffect
    action: str
    resource: str = "*"
    agents: tuple[str, ...] = ("*",)
    principals: tuple[str, ...] = ("*",)
    roles: tuple[str, ...] = ()
    description: str = ""
    def __post_init__(self) -> None:
        if not self.id.strip():
            raise ValueError("rule id must be a non-empty string")
        for name in ("action", "resource"):
            if not getattr(self, name).strip():
                raise ValueError(f"rule {name} must be a non-empty string")
        if not self.agents or not self.principals:
            raise ValueError("agents and principals must contain at least one matcher")
    @staticmethod
    def _matches_any(patterns: tuple[str, ...], value: str) -> bool:
        return any(fnmatchcase(value, pattern) for pattern in patterns)
    def matches(self, request: ToolAction) -> bool:
        if not fnmatchcase(request.action, self.action) or not fnmatchcase(request.resource, self.resource):
            return False
        if not self._matches_any(self.agents, request.agent):
            return False
        if not self._matches_any(self.principals, request.principal.id):
            return False
        return not self.roles or bool(set(self.roles).intersection(request.principal.roles))

@dataclass(frozen=True, slots=True)
class Policy:
    rules: tuple[PolicyRule, ...] = field(default_factory=tuple)
    def __post_init__(self) -> None:
        ids = [rule.id for rule in self.rules]
        if len(ids) != len(set(ids)):
            raise ValueError("policy rule ids must be unique")
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Policy:
        raw_rules = data.get("rules")
        if not isinstance(raw_rules, list):
            raise ValueError("policy document must contain a 'rules' list")
        rules: list[PolicyRule] = []
        for raw in raw_rules:
            if not isinstance(raw, dict):
                raise ValueError("each policy rule must be a mapping")
            try:
                rules.append(PolicyRule(
                    id=str(raw["id"]), effect=RuleEffect(raw["effect"]), action=str(raw["action"]),
                    resource=str(raw.get("resource", "*")), agents=tuple(raw.get("agents", ["*"])),
                    principals=tuple(raw.get("principals", ["*"])), roles=tuple(raw.get("roles", [])),
                    description=str(raw.get("description", "")),
                ))
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"invalid policy rule: {exc}") from exc
        return cls(rules=tuple(rules))
    @classmethod
    def from_yaml(cls, path: str | Path) -> Policy:
        """Load trusted administrative YAML configuration safely."""
        source = Path(path)
        try:
            data = yaml.safe_load(source.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ValueError(f"unable to read policy file: {source}") from exc
        if not isinstance(data, dict):
            raise ValueError("policy document must be a YAML mapping")
        return cls.from_dict(data)



def policy_revision_digest(policy: Policy) -> str:
    """Return the canonical SHA-256 revision used by browser checkpoints."""
    import hashlib
    import json

    if not isinstance(policy, Policy):
        raise TypeError("policy must be a Policy")
    policy_rules = [
        {
            "id": rule.id,
            "effect": rule.effect.value,
            "action": rule.action,
            "resource": rule.resource,
            "agents": list(rule.agents),
            "principals": list(rule.principals),
            "roles": list(rule.roles),
            "description": rule.description,
        }
        for rule in policy.rules
    ]
    canonical = json.dumps(policy_rules, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
