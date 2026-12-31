"""Pure construction of a safe browser continuation after human approval.

This module produces an execution blueprint only. It never opens a browser,
consumes an approval grant, or treats a bootstrap navigation as approved.
Every instruction still requires fresh policy and lease validation at the
runtime action boundary.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Any

from agentproof.browser_worker import BrowserStep
from agentproof.resume_cursor import (
    TrustedResumeCursor,
    canonical_plan_digest,
    canonical_resource,
    compute_resume_cursor_digest,
)


InstructionPurpose = Literal["bootstrap", "approved_action", "continuation"]


@dataclass(frozen=True, slots=True)
class ResumeInstruction:
    """One logical instruction in a continuation blueprint."""

    purpose: InstructionPurpose
    step_index: int
    action: Literal["navigate", "read_page"]
    resource: str
    url: str | None = None


@dataclass(frozen=True, slots=True)
class TrustedResumePlan:
    """Immutable blueprint; it is not an execution capability."""

    tenant_id: str
    run_id: str
    attempt_id: str
    plan_digest: str
    manifest_digest: str
    policy_revision: str
    instructions: tuple[ResumeInstruction, ...]


def build_resume_instructions(
    *,
    plan: Any,
    cursor: TrustedResumeCursor,
    tenant_id: str,
    run_id: str,
    attempt_id: str,
) -> TrustedResumePlan:
    """Build the exact uncompleted suffix, with context-only bootstrap if needed.

    Completed logical steps before the checkpoint are never included. For an
    approved read_page step, the last preceding navigate may be included once
    as a bootstrap instruction to reconstruct page context in a fresh browser
    context. That bootstrap is NOT covered by the read approval: it must pass
    its own fresh manifest and tenant-policy ALLOW decision before navigation.
    The approved action itself must consume its one-time grant at its exact
    action boundary. All later steps require ordinary fresh policy ALLOW.
    """
    if not isinstance(cursor, TrustedResumeCursor):
        raise ValueError("cursor must be a TrustedResumeCursor")
    for name, value in (("tenant_id", tenant_id), ("run_id", run_id), ("attempt_id", attempt_id)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")
    if (
        cursor.tenant_id != tenant_id
        or cursor.run_id != run_id
        or cursor.attempt_id != attempt_id
    ):
        raise PermissionError("resume cursor tenant, run, or attempt identity mismatch")

    steps = getattr(plan, "steps", None)
    plan_digest = getattr(plan, "plan_digest", None)
    manifest_digest = getattr(plan, "manifest_digest", None)
    if not isinstance(steps, tuple) or not 1 <= len(steps) <= 100:
        raise ValueError("authoritative plan must contain between 1 and 100 steps")
    if any(not isinstance(step, BrowserStep) for step in steps):
        raise ValueError("authoritative plan contains an unsupported step")
    recomputed_plan_digest = canonical_plan_digest(steps)
    if plan_digest != recomputed_plan_digest or cursor.plan_digest != recomputed_plan_digest:
        raise PermissionError("resume plan digest does not match the immutable plan")
    if (
        not isinstance(manifest_digest, str)
        or len(manifest_digest) != 64
        or any(char not in "0123456789abcdef" for char in manifest_digest)
        or cursor.manifest_digest != manifest_digest
    ):
        raise PermissionError("resume cursor is bound to a different agent manifest")

    index = cursor.step_index
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(steps):
        raise ValueError("resume cursor step index is outside the immutable plan")

    step = steps[index]
    expected_action = "browser.navigate" if step.action == "navigate" else "browser.read"
    if cursor.action != expected_action:
        raise PermissionError("resume cursor action does not match the immutable plan step")

    if step.action == "navigate":
        if not isinstance(step.url, str) or canonical_resource(step.url) != cursor.resource:
            raise PermissionError("approved navigation resource does not match the immutable plan")
        if cursor.bootstrap_url is not None:
            raise PermissionError("approved navigation cursor cannot contain bootstrap context")
        bootstrap: ResumeInstruction | None = None
    else:
        previous = next(
            (
                (prior_index, prior.url)
                for prior_index, prior in reversed(tuple(enumerate(steps[:index])))
                if prior.action == "navigate" and isinstance(prior.url, str)
            ),
            None,
        )
        if previous is None:
            raise ValueError("approved read_page step has no preceding navigation context")
        prior_index, prior_url = previous
        if (
            cursor.bootstrap_url != prior_url
            or canonical_resource(prior_url) != cursor.resource
        ):
            raise PermissionError("read_page bootstrap does not match the immutable plan context")
        bootstrap = ResumeInstruction(
            purpose="bootstrap",
            step_index=prior_index,
            action="navigate",
            resource=cursor.resource,
            url=prior_url,
        )

    expected_checkpoint = compute_resume_cursor_digest(
        tenant_id=cursor.tenant_id,
        run_id=cursor.run_id,
        attempt_id=cursor.attempt_id,
        step_index=cursor.step_index,
        action=cursor.action,
        resource=cursor.resource,
        plan_digest=cursor.plan_digest,
        manifest_digest=cursor.manifest_digest,
        policy_revision=cursor.policy_revision,
    )
    if cursor.checkpoint_digest != expected_checkpoint:
        raise PermissionError("resume cursor integrity digest is invalid")

    instructions: list[ResumeInstruction] = []
    if bootstrap is not None:
        instructions.append(bootstrap)

    instructions.append(
        ResumeInstruction(
            purpose="approved_action",
            step_index=index,
            action=step.action,
            resource=cursor.resource,
            url=step.url,
        )
    )
    for later_index, later in enumerate(steps[index + 1 :], start=index + 1):
        if later.action == "navigate":
            if not isinstance(later.url, str):
                raise ValueError("continuation navigation is missing its URL")
            later_resource = canonical_resource(later.url)
        else:
            previous_navigation = next(
                (
                    candidate.url
                    for candidate in reversed(steps[:later_index])
                    if candidate.action == "navigate" and isinstance(candidate.url, str)
                ),
                None,
            )
            if previous_navigation is None:
                raise ValueError("continuation read_page has no navigation context")
            later_resource = canonical_resource(previous_navigation)
        instructions.append(
            ResumeInstruction(
                purpose="continuation",
                step_index=later_index,
                action=later.action,
                resource=later_resource,
                url=later.url,
            )
        )

    return TrustedResumePlan(
        tenant_id=cursor.tenant_id,
        run_id=cursor.run_id,
        attempt_id=cursor.attempt_id,
        plan_digest=cursor.plan_digest,
        manifest_digest=cursor.manifest_digest,
        policy_revision=cursor.policy_revision,
        instructions=tuple(instructions),
    )
