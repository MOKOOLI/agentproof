from dataclasses import replace
from agentproof import AgentProof, Policy, PolicyRule, Principal, RuleEffect, ToolAction

def test_hash_chain_verifies_and_detects_mutation():
    engine = AgentProof(Policy((PolicyRule("allow", RuleEffect.ALLOW, "read"),)))
    request = ToolAction("reader", Principal("human-1"), "read", "record-1")
    engine.authorize(request)
    engine.authorize(request)
    assert engine.audit_log.verify()
    engine.audit_log._events[0] = replace(engine.audit_log._events[0], resource="tampered")
    assert not engine.audit_log.verify()
