import pytest
from agentproof import Policy, PolicyRule, RuleEffect

def test_duplicate_rule_ids_rejected():
    rule = PolicyRule("same", RuleEffect.ALLOW, "read")
    with pytest.raises(ValueError, match="unique"):
        Policy((rule, rule))

def test_policy_from_dict():
    policy = Policy.from_dict({"rules": [{"id": "read-only", "effect": "allow", "action": "db.read"}]})
    assert len(policy.rules) == 1 and policy.rules[0].effect is RuleEffect.ALLOW

def test_invalid_effect_rejected():
    with pytest.raises(ValueError, match="invalid policy rule"):
        Policy.from_dict({"rules": [{"id": "bad", "effect": "maybe", "action": "read"}]})

def test_rules_list_required():
    with pytest.raises(ValueError, match="rules"):
        Policy.from_dict({"version": 1})
