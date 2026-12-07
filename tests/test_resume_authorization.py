from __future__ import annotations

from dataclasses import replace

import pytest

from agentproof.approval_gate import ApprovalBinding
from agentproof.manifest import AgentManifest
from agentproof.manifest_policy import ManifestBoundAgentProof
from agentproof.models import DecisionStatus, Principal
from agentproof.policy import Policy, PolicyRule, RuleEffect, policy_revision_digest
from agentproof.resume_authorization import authorize_resume_instruction
from agentproof.resume_plan import ResumeInstruction, TrustedResumePlan


PLAN_DIGEST = "a" * 64
def make_policy(effect: RuleEffect, action: str, resource: str = "example.com", description: str = ""):
    return Policy(rules=(
        PolicyRule(
            id="tenant-rule",
            effect=effect,
            action=action,
            resource=resource,
            description=description,
        ),
    ))


POLICY_REVISION = policy_revision_digest(
    make_policy(RuleEffect.REQUIRE_APPROVAL, "browser.read")
)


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


def make_engine(effect: RuleEffect, action: str, resource: str = "example.com"):
    return ManifestBoundAgentProof(
        make_policy(effect, action, resource), make_manifest()
    )


def make_plan(instruction: ResumeInstruction) -> TrustedResumePlan:
    manifest = make_manifest()
    return TrustedResumePlan(
        tenant_id="tenant-a",
        run_id="run-a",
        attempt_id="attempt-a",
        plan_digest=PLAN_DIGEST,
        manifest_digest=manifest.content_digest(),
        policy_revision=POLICY_REVISION,
        instructions=(instruction,),
    )


def make_approval(manifest: AgentManifest) -> ApprovalBinding:
    return ApprovalBinding(
        tenant_id="tenant-a",
        run_id="run-a",
        attempt_id="attempt-a",
        requested_by="user-a",
        decided_by="admin-b",
        status="approved",
        step_index=4,
        action="browser.read",
        resource="example.com",
        plan_digest=PLAN_DIGEST,
        manifest_digest=manifest.content_digest(),
        policy_revision=POLICY_REVISION,
    )


def test_approved_action_requires_fresh_require_approval_and_exact_binding() -> None:
    instruction = ResumeInstruction(
        purpose="approved_action",
        step_index=4,
        action="read_page",
        resource="example.com",
    )
    manifest = make_manifest()
    engine = make_engine(RuleEffect.REQUIRE_APPROVAL, "browser.read")

    with pytest.raises(PermissionError, match="exact human approval binding"):
        authorize_resume_instruction(
            resume_plan=make_plan(instruction),
            instruction=instruction,
            engine=engine,
            agent_id="read-only-helper",
            principal=Principal("user-a"),
            requester_id="user-a",
            current_policy_revision=policy_revision_digest(
                make_policy(RuleEffect.REQUIRE_APPROVAL, "browser.read")
            ),
        )

    result = authorize_resume_instruction(
        resume_plan=make_plan(instruction),
        instruction=instruction,
        engine=engine,
        agent_id="read-only-helper",
        principal=Principal("user-a"),
        requester_id="user-a",
        current_policy_revision=POLICY_REVISION,
        approval_binding=make_approval(manifest),
    )

    assert result.decision.status is DecisionStatus.REQUIRE_APPROVAL
    assert result.approval is not None
    assert result.approval.attempt_id == "attempt-a"
    assert result.approval.step_index == 4


def test_explicit_deny_is_never_overridden_by_approval() -> None:
    instruction = ResumeInstruction(
        purpose="approved_action",
        step_index=4,
        action="read_page",
        resource="example.com",
    )
    manifest = make_manifest()

    with pytest.raises(PermissionError, match="explicitly denies"):
        authorize_resume_instruction(
            resume_plan=make_plan(instruction),
            instruction=instruction,
            engine=make_engine(RuleEffect.DENY, "browser.read"),
            agent_id="read-only-helper",
            principal=Principal("user-a"),
            requester_id="user-a",
            current_policy_revision=policy_revision_digest(
                make_policy(RuleEffect.DENY, "browser.read")
            ),
            approval_binding=make_approval(manifest),
        )


def test_policy_revision_change_invalidates_old_approval() -> None:
    instruction = ResumeInstruction(
        purpose="approved_action",
        step_index=4,
        action="read_page",
        resource="example.com",
    )
    manifest = make_manifest()
    changed_policy = make_policy(
        RuleEffect.REQUIRE_APPROVAL, "browser.read", description="changed policy"
    )
    engine = ManifestBoundAgentProof(changed_policy, manifest)

    with pytest.raises(PermissionError, match="policy_revision"):
        authorize_resume_instruction(
            resume_plan=make_plan(instruction),
            instruction=instruction,
            engine=engine,
            agent_id="read-only-helper",
            principal=Principal("user-a"),
            requester_id="user-a",
            current_policy_revision=policy_revision_digest(changed_policy),
            approval_binding=make_approval(manifest),
        )

def test_bootstrap_requires_ordinary_allow_and_cannot_reuse_approval() -> None:
    instruction = ResumeInstruction(
        purpose="bootstrap",
        step_index=2,
        action="navigate",
        resource="example.com",
        url="https://example.com/context",
    )
    manifest = make_manifest()

    with pytest.raises(PermissionError, match="fresh ordinary ALLOW"):
        authorize_resume_instruction(
            resume_plan=make_plan(instruction),
            instruction=instruction,
            engine=make_engine(RuleEffect.REQUIRE_APPROVAL, "browser.navigate"),
            agent_id="read-only-helper",
            principal=Principal("user-a"),
            requester_id="user-a",
            current_policy_revision=policy_revision_digest(
                make_policy(RuleEffect.REQUIRE_APPROVAL, "browser.navigate")
            ),
        )

    with pytest.raises(PermissionError, match="cannot be reused"):
        authorize_resume_instruction(
            resume_plan=make_plan(instruction),
            instruction=instruction,
            engine=make_engine(RuleEffect.ALLOW, "browser.navigate"),
            agent_id="read-only-helper",
            principal=Principal("user-a"),
            requester_id="user-a",
            current_policy_revision=policy_revision_digest(
                make_policy(RuleEffect.ALLOW, "browser.navigate")
            ),
            approval_binding=make_approval(manifest),
        )


def test_continuation_requires_fresh_allow_and_no_old_approval() -> None:
    instruction = ResumeInstruction(
        purpose="continuation",
        step_index=5,
        action="read_page",
        resource="example.com",
    )
    with pytest.raises(PermissionError, match="fresh ordinary ALLOW"):
        authorize_resume_instruction(
            resume_plan=make_plan(instruction),
            instruction=instruction,
            engine=make_engine(RuleEffect.REQUIRE_APPROVAL, "browser.read"),
            agent_id="read-only-helper",
            principal=Principal("user-a"),
            requester_id="user-a",
            current_policy_revision=policy_revision_digest(
                make_policy(RuleEffect.REQUIRE_APPROVAL, "browser.read")
            ),
        )

    engine = make_engine(RuleEffect.ALLOW, "browser.read")

    result = authorize_resume_instruction(
        resume_plan=make_plan(instruction),
        instruction=instruction,
        engine=engine,
        agent_id="read-only-helper",
        principal=Principal("user-a"),
        requester_id="user-a",
        current_policy_revision=policy_revision_digest(engine.policy),
    )
    assert result.decision.status is DecisionStatus.ALLOW
    assert result.approval is None


def test_instruction_must_be_part_of_trusted_resume_blueprint() -> None:
    planned = ResumeInstruction(
        purpose="continuation",
        step_index=5,
        action="read_page",
        resource="example.com",
    )
    injected = ResumeInstruction(
        purpose="continuation",
        step_index=6,
        action="navigate",
        resource="example.com",
        url="https://example.com/other",
    )

    with pytest.raises(PermissionError, match="not part of"):
        authorize_resume_instruction(
            resume_plan=make_plan(planned),
            instruction=injected,
            engine=make_engine(RuleEffect.ALLOW, "browser.navigate"),
            agent_id="read-only-helper",
            principal=Principal("user-a"),
            requester_id="user-a",
            current_policy_revision=policy_revision_digest(
                make_policy(RuleEffect.ALLOW, "browser.navigate")
            ),
        )


def test_manifest_ceiling_rejects_resource_even_when_tenant_policy_allows() -> None:
    instruction = ResumeInstruction(
        purpose="continuation",
        step_index=5,
        action="read_page",
        resource="other.example",
    )
    engine = make_engine(RuleEffect.ALLOW, "*", "*")

    with pytest.raises(PermissionError, match="manifest"):
        authorize_resume_instruction(
            resume_plan=make_plan(instruction),
            instruction=instruction,
            engine=engine,
            agent_id="read-only-helper",
            principal=Principal("user-a"),
            requester_id="user-a",
            current_policy_revision=policy_revision_digest(
                make_policy(RuleEffect.ALLOW, "*", "*")
            ),
        )


def test_navigation_url_must_match_instruction_resource() -> None:
    instruction = ResumeInstruction(
        purpose="continuation",
        step_index=5,
        action="navigate",
        resource="example.com",
        url="https://other.example/path",
    )

    with pytest.raises(PermissionError, match="canonical resource"):
        authorize_resume_instruction(
            resume_plan=make_plan(instruction),
            instruction=instruction,
            engine=make_engine(RuleEffect.ALLOW, "browser.navigate"),
            agent_id="read-only-helper",
            principal=Principal("user-a"),
            requester_id="user-a",
            current_policy_revision=policy_revision_digest(
                make_policy(RuleEffect.ALLOW, "browser.navigate")
            ),
        )


def test_resume_gate_binds_runtime_agent_and_principal_to_pinned_identity() -> None:
    instruction = ResumeInstruction(
        purpose="continuation",
        step_index=5,
        action="read_page",
        resource="example.com",
    )
    plan = make_plan(instruction)
    engine = make_engine(RuleEffect.ALLOW, "browser.read")

    with pytest.raises(PermissionError, match="manifest slug"):
        authorize_resume_instruction(
            resume_plan=plan,
            instruction=instruction,
            engine=engine,
            agent_id="different-agent",
            principal=Principal("user-a"),
            requester_id="user-a",
            current_policy_revision=policy_revision_digest(engine.policy),
        )
    with pytest.raises(PermissionError, match="original run requester"):
        authorize_resume_instruction(
            resume_plan=plan,
            instruction=instruction,
            engine=engine,
            agent_id="read-only-helper",
            principal=Principal("attacker"),
            requester_id="user-a",
            current_policy_revision=policy_revision_digest(engine.policy),
        )


def test_approval_attempt_must_match_the_resume_attempt() -> None:
    instruction = ResumeInstruction(
        purpose="approved_action",
        step_index=4,
        action="read_page",
        resource="example.com",
    )
    manifest = make_manifest()
    wrong_attempt = replace(make_approval(manifest), attempt_id="different-attempt")
    engine = make_engine(RuleEffect.REQUIRE_APPROVAL, "browser.read")

    with pytest.raises(PermissionError, match="attempt"):
        authorize_resume_instruction(
            resume_plan=make_plan(instruction),
            instruction=instruction,
            engine=engine,
            agent_id="read-only-helper",
            principal=Principal("user-a"),
            requester_id="user-a",
            current_policy_revision=policy_revision_digest(engine.policy),
            approval_binding=wrong_attempt,
        )


def test_resume_gate_rejects_caller_supplied_policy_revision_not_from_engine() -> None:
    instruction = ResumeInstruction(
        purpose="continuation",
        step_index=5,
        action="read_page",
        resource="example.com",
    )
    engine = make_engine(RuleEffect.ALLOW, "browser.read")

    with pytest.raises(PermissionError, match="active policy engine"):
        authorize_resume_instruction(
            resume_plan=make_plan(instruction),
            instruction=instruction,
            engine=engine,
            agent_id="read-only-helper",
            principal=Principal("user-a"),
            requester_id="user-a",
            current_policy_revision="d" * 64,
        )
