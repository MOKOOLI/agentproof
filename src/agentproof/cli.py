"""Command-line tools for validating and simulating AgentProof policies."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import yaml

from agentproof.models import Principal, ToolAction
from agentproof.policy import Policy
from agentproof.simulation import simulate_policy_change


def _load_actions(path: str | Path) -> list[ToolAction]:
    source = Path(path)
    try:
        payload = yaml.safe_load(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"unable to read action corpus: {source}") from exc
    if not isinstance(payload, list):
        raise ValueError("action corpus must be a YAML list")
    actions = []
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            raise ValueError(f"action at index {index} must be a mapping")
        principal = item.get("principal")
        if not isinstance(principal, dict):
            raise ValueError(f"action at index {index} requires a principal mapping")
        roles = principal.get("roles", [])
        context = item.get("context", {})
        if not isinstance(roles, list) or not all(
            isinstance(role, str) and role.strip() for role in roles
        ):
            raise ValueError(f"action at index {index} principal.roles must be strings")
        if not isinstance(context, dict):
            raise ValueError(f"action at index {index} context must be a mapping")
        try:
            actions.append(ToolAction(
                agent=item["agent"],
                principal=Principal(id=principal["id"], roles=tuple(roles)),
                action=item["action"],
                resource=item["resource"],
                context=context,
                request_id=item.get("request_id"),
            ))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid action at index {index}: {exc}") from exc
    return actions


def _change_payload(change: Any) -> dict[str, Any]:
    return {
        "agent": change.action.agent,
        "principal": change.action.principal.id,
        "action": change.action.action,
        "resource": change.action.resource,
        "previous": change.previous.status.value,
        "proposed": change.proposed.status.value,
        "matched_previous_rules": list(change.previous.matched_rule_ids),
        "matched_proposed_rules": list(change.proposed.matched_rule_ids),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentproof",
        description="Validate and safely compare AI-agent authorization policies.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate", help="validate a policy YAML file")
    validate.add_argument("policy")
    simulate = commands.add_parser("simulate", help="compare two policies against an action corpus")
    simulate.add_argument("--current", required=True)
    simulate.add_argument("--proposed", required=True)
    simulate.add_argument("--actions", required=True)
    simulate.add_argument("--fail-on-new-allow", action="store_true")
    simulate.add_argument("--fail-on-any-change", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            policy = Policy.from_yaml(args.policy)
            print(json.dumps({"valid": True, "rules": len(policy.rules)}))
            return 0
        current = Policy.from_yaml(args.current)
        proposed = Policy.from_yaml(args.proposed)
        report = simulate_policy_change(current, proposed, _load_actions(args.actions))
        output = {
            "actions_evaluated": len(report.changes),
            "status_changes": [_change_payload(c) for c in report.status_changes],
            "newly_allowed": [_change_payload(c) for c in report.newly_allowed],
            "newly_denied": [_change_payload(c) for c in report.newly_denied],
            "approval_requirement_changes": [
                _change_payload(c) for c in report.approval_requirement_changes
            ],
        }
        print(json.dumps(output, indent=2, sort_keys=True))
        if args.fail_on_any_change and report.status_changes:
            return 2
        if args.fail_on_new_allow and report.newly_allowed:
            return 2
        return 0
    except (ValueError, OSError) as exc:
        print(f"agentproof: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
