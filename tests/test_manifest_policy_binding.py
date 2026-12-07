from __future__ import annotations

from agentproof.manifest import AgentManifest
from agentproof.manifest_policy import ManifestBoundAgentProof
from agentproof.models import DecisionStatus, Principal, ToolAction
from agentproof.policy import Policy, PolicyRule, RuleEffect


def make_manifest() -> AgentManifest:
    return AgentManifest.from_dict({
        "schema_version": 1,
        "slug": "read-only-helper",
        "name": "Read only helper",
        "version": "1.0.0",
        "description": "A test agent",
        "publisher_id": "publisher_a",
        "runtime": "python3.12",
        "entrypoint": "agent.main:run",
        "permissions": {
            "actions": ["browser.navigate", "browser.read"],
            "domains": ["example.com"],
            "data_access": [],
        },
    })


def request(action: str = "browser.read", resource: str = "example.com") -> ToolAction:
    return ToolAction(
        agent="read-only-helper",
        principal=Principal("user-a"),
        action=action,
        resource=resource,
    )


def test_manifest_ceiling_allows_only_declared_action_and_exact_domain() -> None:
    policy = Policy(rules=(
        PolicyRule(
            id="tenant-allow",
            effect=RuleEffect.ALLOW,
            action="*",
            resource="*",
        ),
    ))
    engine = ManifestBoundAgentProof(policy, make_manifest())

    assert engine.authorize(request()).status is DecisionStatus.ALLOW
    assert engine.authorize(request("browser.click")).status is DecisionStatus.DENY
    assert engine.authorize(request(resource="sub.example.com")).status is DecisionStatus.DENY
    assert engine.authorize(request(resource="EXAMPLE.COM")).status is DecisionStatus.DENY


def test_manifest_ceiling_cannot_be_expanded_by_tenant_allow_rule() -> None:
    policy = Policy(rules=(
        PolicyRule(
            id="tenant-allow-all",
            effect=RuleEffect.ALLOW,
            action="*",
            resource="*",
        ),
    ))
    engine = ManifestBoundAgentProof(policy, make_manifest())

    decision = engine.authorize(request("browser.navigate", "other.example"))

    assert decision.status is DecisionStatus.DENY
    assert "manifest" in decision.reason
    assert engine.audit_log.verify()


def test_tenant_policy_can_restrict_manifest_permission_with_approval() -> None:
    policy = Policy(rules=(
        PolicyRule(
            id="tenant-approval",
            effect=RuleEffect.REQUIRE_APPROVAL,
            action="browser.read",
            resource="example.com",
        ),
    ))
    engine = ManifestBoundAgentProof(policy, make_manifest())

    decision = engine.authorize(request())

    assert decision.status is DecisionStatus.REQUIRE_APPROVAL
    assert decision.approval_required is True


def test_explicit_tenant_deny_still_wins_for_manifest_allowed_action() -> None:
    policy = Policy(rules=(
        PolicyRule(
            id="tenant-allow",
            effect=RuleEffect.ALLOW,
            action="browser.read",
            resource="example.com",
        ),
        PolicyRule(
            id="tenant-deny",
            effect=RuleEffect.DENY,
            action="browser.read",
            resource="example.com",
        ),
    ))
    engine = ManifestBoundAgentProof(policy, make_manifest())

    assert engine.authorize(request()).status is DecisionStatus.DENY
