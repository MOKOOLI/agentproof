"""Deterministic, fail-closed resume cursor derivation.

A cursor is evidence describing where an approved run may continue. It is not
an execution capability and must never be accepted from a queue payload.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from agentproof.browser_worker import BrowserStep


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ACTIONS = {"navigate": "browser.navigate", "read_page": "browser.read"}


@dataclass(frozen=True, slots=True)
class TrustedResumeCursor:
    """Immutable, plan-bound description of one approved continuation point."""

    tenant_id: str
    run_id: str
    attempt_id: str
    step_index: int
    action: str
    resource: str
    bootstrap_url: str | None
    plan_digest: str
    manifest_digest: str
    policy_revision: str
    checkpoint_digest: str


def _digest(value: str, name: str) -> None:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest")


def _hostname(url: str) -> str:
    parsed = urlparse(url)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("resume plan contains an invalid URL port") from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        raise ValueError("resume plan URLs must be credential-free HTTPS URLs")
    return parsed.hostname.lower()


def canonical_resource(url: str) -> str:
    """Return the canonical hostname for a credential-free HTTPS resource."""
    return _hostname(url)


def canonical_plan_digest(steps: tuple[BrowserStep, ...]) -> str:
    """Recompute the same canonical digest used by the immutable plan store."""
    if not isinstance(steps, tuple) or not 1 <= len(steps) <= 100:
        raise ValueError("resume plan must contain between 1 and 100 steps")
    encoded_steps: list[dict[str, str]] = []
    for step in steps:
        if not isinstance(step, BrowserStep):
            raise ValueError("resume plan contains an unsupported step")
        if step.action == "navigate" and isinstance(step.url, str):
            _hostname(step.url)
            encoded_steps.append({"action": "navigate", "url": step.url})
        elif step.action == "read_page" and step.url is None:
            encoded_steps.append({"action": "read_page"})
        else:
            raise ValueError("resume plan contains an invalid step shape")
    encoded = json.dumps(
        encoded_steps, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def compute_resume_cursor_digest(
    *,
    tenant_id: str,
    run_id: str,
    attempt_id: str,
    step_index: int,
    action: str,
    resource: str,
    plan_digest: str,
    manifest_digest: str,
    policy_revision: str,
) -> str:
    """Compute the canonical integrity digest for a cursor's immutable bindings."""
    for name, value in (
        ("tenant_id", tenant_id), ("run_id", run_id), ("attempt_id", attempt_id),
        ("resource", resource),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")
    if isinstance(step_index, bool) or not isinstance(step_index, int) or step_index < 0:
        raise ValueError("step_index must be a non-negative integer")
    if action not in {"browser.navigate", "browser.read"}:
        raise ValueError("action is not supported by the browser resume protocol")
    for name, value in (
        ("plan_digest", plan_digest), ("manifest_digest", manifest_digest),
        ("policy_revision", policy_revision),
    ):
        _digest(value, name)
    body = json.dumps(
        {
            "tenant_id": tenant_id,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "index": step_index,
            "action": action,
            "resource": resource,
            "plan_digest": plan_digest,
            "manifest_digest": manifest_digest,
            "policy_revision": policy_revision,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def build_trusted_resume_cursor(
    *,
    tenant_id: str,
    run_id: str,
    attempt_id: str,
    plan: Any,
    checkpoint: Mapping[str, Any],
    events: Iterable[Any],
) -> TrustedResumeCursor:
    """Derive a cursor only when plan, approval checkpoint and event history agree.

    Completed logical steps are never returned for replay. For a read_page
    continuation, the most recent earlier navigation is recorded as a context
    bootstrap URL only; it is not a replayed logical step or completion event.
    """
    for name, value in (
        ("tenant_id", tenant_id), ("run_id", run_id), ("attempt_id", attempt_id)
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")

    raw_steps = getattr(plan, "steps", None)
    plan_digest = getattr(plan, "plan_digest", None)
    manifest_digest = getattr(plan, "manifest_digest", None)
    if not isinstance(raw_steps, tuple) or not all(
        isinstance(item, BrowserStep) for item in raw_steps
    ):
        raise ValueError("authoritative plan has an invalid step collection")
    steps: tuple[BrowserStep, ...] = raw_steps
    if not isinstance(plan_digest, str) or not isinstance(manifest_digest, str):
        raise ValueError("authoritative plan digests are missing")
    _digest(plan_digest, "plan_digest")
    _digest(manifest_digest, "manifest_digest")
    if canonical_plan_digest(steps) != plan_digest:
        raise PermissionError("immutable browser plan digest does not match its steps")

    if not isinstance(checkpoint, Mapping):
        raise ValueError("approval checkpoint must be a mapping")
    index = checkpoint.get("index")
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(steps):
        raise ValueError("approval checkpoint step index is invalid")
    step = steps[index]
    if step.action not in _ACTIONS:
        raise ValueError("approval checkpoint references an unsupported plan action")
    action = _ACTIONS[step.action]
    if checkpoint.get("action") != action:
        raise PermissionError("approval action does not match the pinned plan step")

    if step.action == "navigate":
        if step.url is None:
            raise ValueError("approved navigation step has no URL")
        resource = _hostname(step.url)
        bootstrap_url = None
    else:
        previous_navigation = next(
            (
                candidate.url
                for candidate in reversed(steps[:index])
                if candidate.action == "navigate" and candidate.url is not None
            ),
            None,
        )
        if previous_navigation is None:
            raise ValueError("read_page resume has no earlier navigation context")
        resource = _hostname(previous_navigation)
        bootstrap_url = previous_navigation

    if checkpoint.get("resource") != resource:
        raise PermissionError("approval resource does not match the pinned plan step")
    if checkpoint.get("plan_digest") != plan_digest:
        raise PermissionError("approval is bound to a different browser plan")
    if checkpoint.get("manifest_digest") != manifest_digest:
        raise PermissionError("approval is bound to a different agent manifest")
    raw_policy_revision = checkpoint.get("policy_revision")
    if not isinstance(raw_policy_revision, str):
        raise ValueError("approval checkpoint policy revision is missing")
    policy_revision = raw_policy_revision
    _digest(policy_revision, "policy_revision")

    progress: list[tuple[str, int]] = []
    checkpoint_count = 0
    for event in events:
        event_type = getattr(event, "event_type", None)
        payload = getattr(event, "payload", None)
        if isinstance(event, Mapping):
            event_type = event.get("event_type", event_type)
            payload = event.get("payload", payload)
        if not isinstance(payload, Mapping):
            continue
        event_index = payload.get("index")
        if event_type in {"worker.step_started", "worker.step_completed"}:
            if (
                isinstance(event_index, bool)
                or not isinstance(event_index, int)
                or not 0 <= event_index < len(steps)
            ):
                raise ValueError("worker event contains an invalid step index")
            expected_action = _ACTIONS.get(steps[event_index].action)
            if payload.get("action") != steps[event_index].action:
                raise PermissionError("worker event action does not match the pinned plan step")
            if expected_action is None:
                raise ValueError("worker event references an unsupported plan action")
            progress.append(
                ("started" if event_type == "worker.step_started" else "completed", event_index)
            )
        elif event_type == "worker.approval_required":
            checkpoint_count += 1
            if any(payload.get(key) != checkpoint.get(key) for key in (
                "index", "action", "resource", "plan_digest",
                "manifest_digest", "policy_revision",
            )):
                raise PermissionError("event history contains a different approval checkpoint")
            if event_index != index:
                raise PermissionError("approval event step index does not match checkpoint")
            progress.append(("approval", index))

    expected_progress = [
        item
        for completed_index in range(index)
        for item in (("started", completed_index), ("completed", completed_index))
    ]
    expected_progress.append(("started", index))
    expected_progress.append(("approval", index))
    if checkpoint_count != 1 or progress != expected_progress:
        raise PermissionError(
            "worker history is not a contiguous, ordered path to this approval checkpoint"
        )

    checkpoint_digest = compute_resume_cursor_digest(
        tenant_id=tenant_id,
        run_id=run_id,
        attempt_id=attempt_id,
        step_index=index,
        action=action,
        resource=resource,
        plan_digest=plan_digest,
        manifest_digest=manifest_digest,
        policy_revision=policy_revision,
    )
    return TrustedResumeCursor(
        tenant_id=tenant_id,
        run_id=run_id,
        attempt_id=attempt_id,
        step_index=index,
        action=action,
        resource=resource,
        bootstrap_url=bootstrap_url,
        plan_digest=plan_digest,
        manifest_digest=manifest_digest,
        policy_revision=policy_revision,
        checkpoint_digest=checkpoint_digest,
    )
