"""Single-use, action-bound approval primitives.

The default in-memory store is suitable for tests and single-process prototypes.
Use SQLiteApprovalStore for durable, same-host atomic consumption.
"""
from __future__ import annotations

import hashlib
import json
import math
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Protocol

from agentproof.models import ToolAction


@dataclass(frozen=True, slots=True)
class ApprovalGrant:
    """Opaque bearer token issued after an external human-approval step."""

    token: str = field(repr=False)
    action_digest: str
    policy_version: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ApprovalReceipt:
    """Evidence that a matching approval token was consumed exactly once."""

    action_digest: str
    policy_version: str
    approved_by: str
    consumed_at: datetime
    expires_at: datetime


@dataclass(slots=True)
class _ApprovalRecord:
    action_digest: str
    policy_version: str
    approved_by: str
    expires_at: datetime
    consumed: bool = False


class ApprovalStore(Protocol):
    """Storage contract for approval grants."""

    def put(self, token_digest: str, record: _ApprovalRecord) -> None: ...

    def consume(
        self,
        token_digest: str,
        expected_action_digest: str,
        policy_version: str,
        now: datetime,
    ) -> ApprovalReceipt | None: ...


def action_digest(action: ToolAction, policy_version: str) -> str:
    """Return a stable digest binding identity, action, context, and policy version."""
    if not isinstance(policy_version, str) or not policy_version.strip():
        raise ValueError("policy_version must be a non-empty string")

    principal = action.principal
    payload = {
        "schema": "agentproof.action.v1",
        "agent": action.agent,
        "principal": {"id": principal.id, "roles": sorted(principal.roles)},
        "action": action.action,
        "resource": action.resource,
        "request_id": action.request_id,
        "context": action.context,
        "policy_version": policy_version,
    }
    try:
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "action context must contain only finite JSON-compatible values"
        ) from exc
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class InMemoryApprovalStore:
    """Thread-safe, single-process store with atomic one-time token consumption."""

    def __init__(self) -> None:
        self._records: dict[str, _ApprovalRecord] = {}
        self._lock = Lock()

    def put(self, token_digest: str, record: _ApprovalRecord) -> None:
        with self._lock:
            self._records[token_digest] = record

    def consume(
        self,
        token_digest: str,
        expected_action_digest: str,
        policy_version: str,
        now: datetime,
    ) -> ApprovalReceipt | None:
        with self._lock:
            record = self._records.get(token_digest)
            if record is None or record.consumed:
                return None
            if now >= record.expires_at:
                record.consumed = True
                return None
            if (
                record.action_digest != expected_action_digest
                or record.policy_version != policy_version
            ):
                return None

            record.consumed = True
            return ApprovalReceipt(
                action_digest=record.action_digest,
                policy_version=record.policy_version,
                approved_by=record.approved_by,
                consumed_at=now,
                expires_at=record.expires_at,
            )


class ApprovalManager:
    """Issue and consume approvals bound to one exact action and policy version.

    The caller must authenticate the human approver before invoking approve.
    This class does not authenticate users, execute tools, or enforce policy itself.
    """

    def __init__(self, store: ApprovalStore | None = None) -> None:
        self.store = store if store is not None else InMemoryApprovalStore()

    def approve(
        self,
        action: ToolAction,
        *,
        policy_version: str,
        approved_by: str,
        ttl_seconds: int | float = 300,
        now: datetime | None = None,
    ) -> ApprovalGrant:
        if not isinstance(approved_by, str) or not approved_by.strip():
            raise ValueError("approved_by must be a non-empty identifier")
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, (int, float))
            or not math.isfinite(ttl_seconds)
            or ttl_seconds <= 0
        ):
            raise ValueError("ttl_seconds must be a finite number greater than zero")

        issued_at = now if now is not None else datetime.now(UTC)
        if issued_at.tzinfo is None or issued_at.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        digest = action_digest(action, policy_version)
        expires_at = issued_at + timedelta(seconds=ttl_seconds)

        token = secrets.token_urlsafe(32)
        token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self.store.put(
            token_digest,
            _ApprovalRecord(
                action_digest=digest,
                policy_version=policy_version,
                approved_by=approved_by,
                expires_at=expires_at,
            ),
        )
        return ApprovalGrant(
            token=token,
            action_digest=digest,
            policy_version=policy_version,
            expires_at=expires_at,
        )

    def consume(
        self,
        token: str,
        action: ToolAction,
        *,
        policy_version: str,
        now: datetime | None = None,
    ) -> ApprovalReceipt | None:
        if not isinstance(token, str) or not token:
            return None
        consumed_at = now if now is not None else datetime.now(UTC)
        if consumed_at.tzinfo is None or consumed_at.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        digest = action_digest(action, policy_version)
        token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return self.store.consume(token_digest, digest, policy_version, consumed_at)
