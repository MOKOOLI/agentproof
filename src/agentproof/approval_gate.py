"""Fail-closed validation of human approval at a browser action boundary.

This module validates approval evidence against a fresh policy decision and the
exact action about to execute. It does not consume durable state or authorize
side effects by itself; the caller must atomically consume a one-time grant
under the active worker lease before invoking the browser.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from agentproof.models import Decision, DecisionStatus


_SHA256 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class ApprovalBinding:
    """Immutable approval evidence loaded from the authoritative store."""

    tenant_id: str
    run_id: str
    attempt_id: str
    requested_by: str
    decided_by: str
    status: str
    step_index: int
    action: str
    resource: str
    plan_digest: str
    manifest_digest: str
    policy_revision: str


@dataclass(frozen=True, slots=True)
class CurrentBrowserAction:
    """Fresh, server-derived identity and policy bindings at execution time."""

    tenant_id: str
    run_id: str
    requester_id: str
    step_index: int
    action: str
    resource: str
    plan_digest: str
    manifest_digest: str
    policy_revision: str


@dataclass(frozen=True, slots=True)
class ApprovalAuthorization:
    """Validated, action-specific evidence; not a reusable execution token."""

    tenant_id: str
    run_id: str
    attempt_id: str
    step_index: int
    action: str
    resource: str
    plan_digest: str
    manifest_digest: str
    policy_revision: str
    approval_digest: str


def validate_approved_browser_action(
    decision: Decision,
    approval: ApprovalBinding,
    current: CurrentBrowserAction,
) -> ApprovalAuthorization:
    """Validate an approved checkpoint without ever overriding explicit DENY.

    The current policy must still return REQUIRE_APPROVAL for the same action.
    A changed policy revision, manifest, plan, resource, or step invalidates
    the approval. The requester cannot approve their own request.
    """
    if decision.status is DecisionStatus.DENY:
        raise PermissionError("current policy explicitly denies this browser action")
    if decision.status is not DecisionStatus.REQUIRE_APPROVAL:
        raise PermissionError("approval evidence is accepted only for REQUIRE_APPROVAL")
    if not decision.approval_required:
        raise PermissionError("current policy decision is not marked approval-required")

    for name, value in (
        ("tenant_id", current.tenant_id),
        ("run_id", current.run_id),
        ("requester_id", current.requester_id),
        ("action", current.action),
        ("resource", current.resource),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")
    if (
        isinstance(current.step_index, bool)
        or not isinstance(current.step_index, int)
        or current.step_index < 0
    ):
        raise ValueError("step_index must be a non-negative integer")

    for name, value in (
        ("plan_digest", current.plan_digest),
        ("manifest_digest", current.manifest_digest),
        ("policy_revision", current.policy_revision),
    ):
        if not isinstance(value, str) or not _SHA256.fullmatch(value):
            raise ValueError(f"{name} must be a lowercase SHA-256 digest")

    # Validate the stored approval identity fields before hashing them. In
    # particular, bool is an int subclass, so reject it as a step index.
    for name, value in (
        ("approval.tenant_id", approval.tenant_id),
        ("approval.run_id", approval.run_id),
        ("approval.attempt_id", approval.attempt_id),
        ("approval.requested_by", approval.requested_by),
        ("approval.decided_by", approval.decided_by),
        ("approval.action", approval.action),
        ("approval.resource", approval.resource),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")
    if (
        isinstance(approval.step_index, bool)
        or not isinstance(approval.step_index, int)
        or approval.step_index < 0
    ):
        raise ValueError("approval.step_index must be a non-negative integer")
    if approval.status != "approved":
        raise PermissionError("browser approval is not approved")
    if approval.decided_by == approval.requested_by:
        raise PermissionError("browser approval lacks an independent approver")
    if approval.requested_by != current.requester_id:
        raise PermissionError("approval requester does not match the browser run")
    bindings = (
        ("tenant_id", approval.tenant_id, current.tenant_id),
        ("run_id", approval.run_id, current.run_id),
        ("step_index", approval.step_index, current.step_index),
        ("action", approval.action, current.action),
        ("resource", approval.resource, current.resource),
        ("plan_digest", approval.plan_digest, current.plan_digest),
        ("manifest_digest", approval.manifest_digest, current.manifest_digest),
        ("policy_revision", approval.policy_revision, current.policy_revision),
    )
    for name, approved, actual in bindings:
        if approved != actual:
            raise PermissionError(f"approval {name} does not match the current browser action")

    body = json.dumps(
        {
            "tenant_id": current.tenant_id,
            "run_id": current.run_id,
            "attempt_id": approval.attempt_id,
            "step_index": current.step_index,
            "action": current.action,
            "resource": current.resource,
            "plan_digest": current.plan_digest,
            "manifest_digest": current.manifest_digest,
            "policy_revision": current.policy_revision,
            "decided_by": approval.decided_by,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return ApprovalAuthorization(
        tenant_id=current.tenant_id,
        run_id=current.run_id,
        attempt_id=approval.attempt_id,
        step_index=current.step_index,
        action=current.action,
        resource=current.resource,
        plan_digest=current.plan_digest,
        manifest_digest=current.manifest_digest,
        policy_revision=current.policy_revision,
        approval_digest=digest,
    )
