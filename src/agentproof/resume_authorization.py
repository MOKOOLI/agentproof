"""Fresh policy gate for each instruction in a trusted resume blueprint.

The gate does not execute browser actions or consume a durable execution grant.
It ensures only the instruction tagged approved_action may use approval evidence;
bootstrap and continuation instructions require a fresh ordinary ALLOW.
"""
from __future__ import annotations

from dataclasses import dataclass

from agentproof.approval_gate import (
    ApprovalAuthorization,
    ApprovalBinding,
    CurrentBrowserAction,
    validate_approved_browser_action,
)
from agentproof.manifest_policy import ManifestBoundAgentProof
from agentproof.models import Decision, DecisionStatus, Principal, ToolAction
from agentproof.resume_plan import ResumeInstruction, TrustedResumePlan
from agentproof.policy import policy_revision_digest
from agentproof.resume_cursor import canonical_resource


@dataclass(frozen=True, slots=True)
class ResumeInstructionAuthorization:
    """Fresh decision for one planned instruction; not a side-effect token."""

    instruction: ResumeInstruction
    decision: Decision
    policy_revision: str
    approval: ApprovalAuthorization | None = None


def authorize_resume_instruction(
    *,
    resume_plan: TrustedResumePlan,
    instruction: ResumeInstruction,
    engine: ManifestBoundAgentProof,
    agent_id: str,
    principal: Principal,
    requester_id: str,
    current_policy_revision: str,
    approval_binding: ApprovalBinding | None = None,
) -> ResumeInstructionAuthorization:
    """Authorize one instruction against the pinned manifest and current policy.

    Only the instruction tagged approved_action may use the exact human
    approval binding. Context bootstrap and all later continuation steps
    must receive ordinary ALLOW decisions. REQUIRE_APPROVAL on any of
    those steps means pause for a new approval; DENY always fails closed.
    The caller must additionally validate the live page hostname for reads,
    active queue lease, cancellation, deadline and budgets, then consume the
    one-time PostgreSQL execution grant immediately before the browser call.
    """
    if not isinstance(engine, ManifestBoundAgentProof):
        raise TypeError("engine must enforce the pinned manifest permission ceiling")
    if not isinstance(resume_plan, TrustedResumePlan):
        raise TypeError("resume_plan must be a TrustedResumePlan")
    if not isinstance(instruction, ResumeInstruction):
        raise TypeError("instruction must be a ResumeInstruction")
    if not isinstance(principal, Principal):
        raise TypeError("principal must be an authenticated Principal")
    for name, value in (
        ("plan_digest", resume_plan.plan_digest),
        ("manifest_digest", resume_plan.manifest_digest),
        ("policy_revision", resume_plan.policy_revision),
    ):
        if (
            not isinstance(value, str)
            or len(value) != 64
            or any(char not in "0123456789abcdef" for char in value)
        ):
            raise ValueError(f"{name} must be a lowercase SHA-256 digest")
    if engine.manifest_digest != resume_plan.manifest_digest:
        raise PermissionError("resume runtime is not bound to the pinned plan manifest")
    if engine.manifest_slug != agent_id:
        raise PermissionError("runtime agent identity does not match the pinned manifest slug")
    if principal.id != requester_id:
        raise PermissionError("runtime principal does not match the original run requester")
    if (
        not isinstance(resume_plan.instructions, tuple)
        or not resume_plan.instructions
        or any(not isinstance(item, ResumeInstruction) for item in resume_plan.instructions)
    ):
        raise ValueError("trusted resume plan contains an invalid instruction collection")
    if instruction not in resume_plan.instructions:
        raise PermissionError("instruction is not part of the trusted resume blueprint")
    if (
        isinstance(instruction.step_index, bool)
        or not isinstance(instruction.step_index, int)
        or instruction.step_index < 0
    ):
        raise ValueError("instruction step_index must be a non-negative integer")
    if instruction.purpose not in {"bootstrap", "approved_action", "continuation"}:
        raise ValueError("instruction purpose is unsupported")
    if (
        not isinstance(instruction.resource, str)
        or not instruction.resource
        or instruction.resource != instruction.resource.lower()
        or canonical_resource(f"https://{instruction.resource}") != instruction.resource
    ):
        raise ValueError("instruction resource must be a canonical lowercase hostname")
    for name, value in (
        ("agent_id", agent_id),
        ("requester_id", requester_id),
        ("tenant_id", resume_plan.tenant_id),
        ("run_id", resume_plan.run_id),
        ("attempt_id", resume_plan.attempt_id),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")
    if (
        not isinstance(current_policy_revision, str)
        or len(current_policy_revision) != 64
        or any(char not in "0123456789abcdef" for char in current_policy_revision)
    ):
        raise ValueError("current_policy_revision must be a lowercase SHA-256 digest")
    actual_policy_revision = policy_revision_digest(engine.policy)
    if current_policy_revision != actual_policy_revision:
        raise PermissionError("current policy revision does not match the active policy engine")

    if instruction.action == "navigate":
        if not isinstance(instruction.url, str):
            raise ValueError("navigate instruction requires a URL")
        if canonical_resource(instruction.url) != instruction.resource:
            raise PermissionError("instruction URL does not match its canonical resource")
        action = "browser.navigate"
    elif instruction.action == "read_page":
        if instruction.url is not None:
            raise ValueError("read_page instruction must not contain a URL")
        action = "browser.read"
    else:
        raise ValueError("resume instruction action is unsupported")

    request = ToolAction(
        agent=agent_id,
        principal=principal,
        action=action,
        resource=instruction.resource,
        context={
            "browser_mode": "read_only",
            "domain": instruction.resource,
            "resume_purpose": instruction.purpose,
            "step_index": instruction.step_index,
        },
    )
    decision = engine.authorize(request)

    # An explicit policy DENY is authoritative and must be reported before
    # checking whether the historical approval's policy revision is stale.
    if decision.status is DecisionStatus.DENY:
        raise PermissionError(f"active policy explicitly denies this resume action: {decision.reason}")

    if instruction.purpose == "approved_action":
        if current_policy_revision != resume_plan.policy_revision:
            raise PermissionError("policy_revision changed since the approved checkpoint")
        if not isinstance(approval_binding, ApprovalBinding):
            raise PermissionError("approved action requires its exact human approval binding")
        if approval_binding.attempt_id != resume_plan.attempt_id:
            raise PermissionError("approval attempt does not match the trusted resume attempt")
        authorization = validate_approved_browser_action(
            decision,
            approval_binding,
            CurrentBrowserAction(
                tenant_id=resume_plan.tenant_id,
                run_id=resume_plan.run_id,
                requester_id=requester_id,
                step_index=instruction.step_index,
                action=action,
                resource=instruction.resource,
                plan_digest=resume_plan.plan_digest,
                manifest_digest=resume_plan.manifest_digest,
                policy_revision=current_policy_revision,
            ),
        )
        return ResumeInstructionAuthorization(
            instruction=instruction,
            decision=decision,
            policy_revision=current_policy_revision,
            approval=authorization,
        )

    if approval_binding is not None:
        raise PermissionError("approval evidence cannot be reused for bootstrap or continuation")
    if (
        decision.status is DecisionStatus.REQUIRE_APPROVAL
        and instruction.purpose == "continuation"
    ):
        # The executor must durably pause the run and create a fresh,
        # checkpoint-bound human approval request. No browser action may run.
        return ResumeInstructionAuthorization(
            instruction=instruction,
            decision=decision,
            policy_revision=current_policy_revision,
        )
    if decision.status is not DecisionStatus.ALLOW:
        raise PermissionError(
            "bootstrap and continuation instructions require a fresh ordinary ALLOW "
            "or an explicit human-approval pause: "
            f"{decision.reason}"
        )
    return ResumeInstructionAuthorization(
        instruction=instruction,
        decision=decision,
        policy_revision=current_policy_revision,
    )
