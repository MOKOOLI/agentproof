from agentproof import Policy, PolicyRule, Principal, RuleEffect, ToolAction
from agentproof.engine import AgentProof
from agentproof.simulation import simulate_policy_change


def make_action(action_name="customer.read", resource="customer:42"):
    return ToolAction(
        agent="support-agent",
        principal=Principal("support-user-1", ("support",)),
        action=action_name,
        resource=resource,
    )


def test_simulation_identifies_newly_allowed_action():
    old = Policy()
    proposed = Policy((PolicyRule("read", RuleEffect.ALLOW, "customer.read"),))

    report = simulate_policy_change(old, proposed, [make_action()])

    assert len(report.newly_allowed) == 1
    assert report.newly_allowed[0].previous.denied
    assert report.newly_allowed[0].proposed.allowed


def test_simulation_identifies_newly_denied_action():
    old = Policy((PolicyRule("read", RuleEffect.ALLOW, "customer.read"),))
    proposed = Policy((PolicyRule("block", RuleEffect.DENY, "customer.read"),))

    report = simulate_policy_change(old, proposed, [make_action()])

    assert len(report.newly_denied) == 1
    assert report.newly_denied[0].previous.allowed
    assert report.newly_denied[0].proposed.denied


def test_simulation_identifies_approval_transition():
    old = Policy((PolicyRule("read", RuleEffect.ALLOW, "customer.read"),))
    proposed = Policy(
        (PolicyRule("review", RuleEffect.REQUIRE_APPROVAL, "customer.read"),)
    )

    report = simulate_policy_change(old, proposed, [make_action()])

    assert len(report.approval_requirement_changes) == 1
    assert report.approval_requirement_changes[0].proposed.requires_approval


def test_simulation_is_side_effect_free_for_engine_audit_log():
    policy = Policy((PolicyRule("read", RuleEffect.ALLOW, "customer.read"),))
    engine = AgentProof(policy)
    action = make_action()
    engine.authorize(action)
    before = len(engine.audit_log.events)

    simulate_policy_change(policy, Policy(), [action])

    assert len(engine.audit_log.events) == before


def test_simulation_does_not_flag_unchanged_status():
    policy = Policy((PolicyRule("read", RuleEffect.ALLOW, "customer.read"),))
    report = simulate_policy_change(policy, policy, [make_action()])

    assert report.status_changes == ()
    assert report.newly_allowed == ()
    assert report.newly_denied == ()
