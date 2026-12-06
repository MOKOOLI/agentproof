from agentproof import AgentProof, DecisionStatus, Policy, PolicyRule, Principal, RuleEffect, ToolAction
from agentproof.middleware import authorize_and_execute


def make_action(action="document.read"):
    return ToolAction(
        agent="docs-agent",
        principal=Principal("user-1", ("reader",)),
        action=action,
        resource="document:42",
        context={"source": "unit-test"},
        request_id="request-1",
    )


def test_allow_executes_tool_once_and_returns_output():
    engine = AgentProof(
        Policy((PolicyRule(id="allow-read", effect=RuleEffect.ALLOW, action="document.read"),))
    )
    calls = []

    result = authorize_and_execute(engine, make_action(), lambda request: calls.append(request.resource) or "ok")

    assert result.decision.status is DecisionStatus.ALLOW
    assert result.executed is True
    assert result.output == "ok"
    assert calls == ["document:42"]
    assert len(engine.audit_log.events) == 1
    assert engine.audit_log.verify()


def test_default_deny_never_calls_executor():
    engine = AgentProof(Policy())
    calls = []

    result = authorize_and_execute(engine, make_action(), lambda request: calls.append(request))

    assert result.decision.status is DecisionStatus.DENY
    assert result.executed is False
    assert result.output is None
    assert calls == []


def test_explicit_deny_overrides_allow_and_never_calls_executor():
    engine = AgentProof(
        Policy(
            (
                PolicyRule(id="allow-all", effect=RuleEffect.ALLOW, action="document.*"),
                PolicyRule(id="deny-read", effect=RuleEffect.DENY, action="document.read"),
            )
        )
    )
    calls = []

    result = authorize_and_execute(engine, make_action(), lambda request: calls.append(request))

    assert result.decision.status is DecisionStatus.DENY
    assert result.executed is False
    assert calls == []


def test_require_approval_holds_action_without_executing():
    engine = AgentProof(
        Policy(
            (
                PolicyRule(
                    id="approval-required",
                    effect=RuleEffect.REQUIRE_APPROVAL,
                    action="document.read",
                ),
            )
        )
    )
    calls = []

    result = authorize_and_execute(engine, make_action(), lambda request: calls.append(request))

    assert result.decision.status is DecisionStatus.REQUIRE_APPROVAL
    assert result.executed is False
    assert calls == []


def test_executor_exception_is_not_hidden():
    import pytest

    engine = AgentProof(
        Policy((PolicyRule(id="allow-read", effect=RuleEffect.ALLOW, action="document.read"),))
    )

    def fail(_request):
        raise RuntimeError("downstream tool failed")

    with pytest.raises(RuntimeError, match="downstream tool failed"):
        authorize_and_execute(engine, make_action(), fail)
