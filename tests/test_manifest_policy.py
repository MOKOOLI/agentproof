from __future__ import annotations

from agentproof.manifest import AgentManifest
from agentproof.manifest_policy import ManifestBoundAgentProof
from agentproof.models import DecisionStatus, Principal, ToolAction
from agentproof.policy import Policy, PolicyRule, RuleEffect


def manifest() -> AgentManifest:
    return AgentManifest.from_dict({
        "schema_version": 1, "slug": "policy-ceiling", "name": "Policy Ceiling",
        "version": "1.0.0", "description": "test", "publisher_id": "publisher_a",
        "runtime": "python3.12", "entrypoint": "agent.main:run",
        "permissions": {
            "actions": ["browser.navigate", "browser.read"],
            "domains": ["docs.example.com"], "data_access": [],
        },
    })


def request(action: str, resource: str) -> ToolAction:
    return ToolAction(
        agent="policy-ceiling", principal=Principal("user-a"),
        action=action, resource=resource,
    )


def test_manifest_ceiling_denies_unlisted_action_even_if_tenant_policy_allows() -> None:
    tenant_policy = Policy(rules=(
        PolicyRule("tenant-allow-all", RuleEffect.ALLOW, "*", "*"),
    ))
    engine = ManifestBoundAgentProof(tenant_policy, manifest())
    decision = engine.authorize(request("browser.publish", "docs.example.com"))
    assert decision.status is DecisionStatus.DENY
    assert engine.audit_log.verify()


def test_manifest_ceiling_denies_unlisted_domain_even_if_tenant_policy_allows() -> None:
    tenant_policy = Policy(rules=(
        PolicyRule("tenant-allow-all", RuleEffect.ALLOW, "*", "*"),
    ))
    engine = ManifestBoundAgentProof(tenant_policy, manifest())
    decision = engine.authorize(request("browser.read", "attacker.example.net"))
    assert decision.status is DecisionStatus.DENY


def test_manifest_ceiling_and_tenant_policy_must_both_allow() -> None:
    engine = ManifestBoundAgentProof(Policy(rules=()), manifest())
    decision = engine.authorize(request("browser.read", "docs.example.com"))
    assert decision.status is DecisionStatus.DENY


def test_manifest_ceiling_allows_only_when_both_layers_allow() -> None:
    tenant_policy = Policy(rules=(
        PolicyRule(
            "tenant-read-allow", RuleEffect.ALLOW,
            "browser.read", "docs.example.com",
        ),
    ))
    engine = ManifestBoundAgentProof(tenant_policy, manifest())
    decision = engine.authorize(request("browser.read", "docs.example.com"))
    assert decision.status is DecisionStatus.ALLOW
