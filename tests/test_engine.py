from agentproof import AgentProof, DecisionStatus, Policy, PolicyRule, Principal, RuleEffect, ToolAction

def request(action="email.send", resource="customer:42"):
    return ToolAction("support-agent", Principal("user-123", ("support",)), action, resource)

def test_explicit_allow():
    decision = AgentProof(Policy((PolicyRule("allow-email", RuleEffect.ALLOW, "email.send"),))).authorize(request())
    assert decision.status is DecisionStatus.ALLOW and decision.allowed

def test_default_deny():
    decision = AgentProof(Policy()).authorize(request())
    assert decision.status is DecisionStatus.DENY and decision.denied
    assert "default deny" in decision.reason

def test_deny_overrides_allow_independent_of_order():
    rules = (PolicyRule("allow-all", RuleEffect.ALLOW, "*"), PolicyRule("deny-email", RuleEffect.DENY, "email.send"))
    assert AgentProof(Policy(rules)).authorize(request()).denied

def test_approval_is_not_allow():
    rule = PolicyRule("approval", RuleEffect.REQUIRE_APPROVAL, "email.send")
    decision = AgentProof(Policy((rule,))).authorize(request())
    assert decision.status is DecisionStatus.REQUIRE_APPROVAL
    assert decision.requires_approval and not decision.allowed

def test_agent_principal_resource_and_role_are_scoped():
    rule = PolicyRule("scoped", RuleEffect.ALLOW, "email.send", "customer:42", ("support-*",), ("user-*",), ("support",))
    engine = AgentProof(Policy((rule,)))
    assert engine.authorize(request()).allowed
    assert engine.authorize(ToolAction("other", Principal("user-123", ("support",)), "email.send", "customer:42")).denied
    assert engine.authorize(ToolAction("support-agent", Principal("user-123"), "email.send", "customer:42")).denied

def test_decision_is_audited():
    engine = AgentProof(Policy((PolicyRule("allow", RuleEffect.ALLOW, "email.send"),)))
    engine.authorize(request())
    assert len(engine.audit_log.events) == 1 and engine.audit_log.verify()
