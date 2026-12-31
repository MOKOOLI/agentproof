"""Portable Ed25519 signatures for consumed approval receipts.

A signed receipt proves that an approval grant was consumed for the bound
action and policy version. It does NOT prove that the tool was executed.
"""
from __future__ import annotations

import base64
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from agentproof.approvals import ApprovalReceipt

_SCHEMA = "agentproof.signed-approval-receipt.v1"


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("receipt timestamps must be timezone-aware")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _canonical_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


@dataclass(frozen=True, slots=True)
class SignedApprovalReceipt:
    """Portable signed evidence of one consumed approval grant."""

    schema: str
    receipt_id: str
    key_id: str
    issuer: str
    action_digest: str
    policy_version: str
    approved_by: str
    consumed_at: str
    expires_at: str
    signature: str

    def payload(self) -> dict[str, str]:
        """Return the exact versioned payload covered by the signature."""
        return {
            "schema": self.schema,
            "receipt_id": self.receipt_id,
            "key_id": self.key_id,
            "issuer": self.issuer,
            "action_digest": self.action_digest,
            "policy_version": self.policy_version,
            "approved_by": self.approved_by,
            "consumed_at": self.consumed_at,
            "expires_at": self.expires_at,
        }

    def to_dict(self) -> dict[str, str]:
        """Return a JSON-compatible representation including its signature."""
        return {**self.payload(), "signature": self.signature}

    def to_json(self) -> str:
        """Serialize the signed receipt as canonical JSON."""
        return _canonical_json(self.to_dict()).decode("utf-8")

    @classmethod
    def from_json(cls, value: str) -> SignedApprovalReceipt:
        """Parse a portable receipt, rejecting unknown or missing fields."""
        try:
            payload = json.loads(value)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("receipt must be valid JSON") from exc
        expected = {
            "schema", "receipt_id", "key_id", "issuer", "action_digest",
            "policy_version", "approved_by", "consumed_at", "expires_at",
            "signature",
        }
        if not isinstance(payload, dict) or set(payload) != expected:
            raise ValueError("receipt fields do not match the supported schema")
        if not all(isinstance(item, str) for item in payload.values()):
            raise ValueError("all receipt fields must be strings")
        return cls(**payload)


def sign_approval_receipt(
    receipt: ApprovalReceipt,
    *,
    private_key: Any,
    key_id: str,
    issuer: str,
) -> SignedApprovalReceipt:
    """Sign a consumed approval receipt using an Ed25519 private key.

    Keep private keys in a KMS/HSM or secret manager; never embed them in an
    agent or repository.
    """
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:
        raise ImportError("Ed25519 receipts require agentproof[signing]") from exc

    if not isinstance(private_key, Ed25519PrivateKey):
        raise TypeError("private_key must be an Ed25519PrivateKey")
    if not isinstance(key_id, str) or not key_id.strip():
        raise ValueError("key_id must be a non-empty string")
    if not isinstance(issuer, str) or not issuer.strip():
        raise ValueError("issuer must be a non-empty string")
    if receipt.consumed_at.tzinfo is None or receipt.consumed_at.utcoffset() is None:
        raise ValueError("consumed_at must be timezone-aware")
    if receipt.expires_at.tzinfo is None or receipt.expires_at.utcoffset() is None:
        raise ValueError("expires_at must be timezone-aware")
    if receipt.consumed_at > receipt.expires_at:
        raise ValueError("cannot sign a receipt consumed after its expiry")

    payload = {
        "schema": _SCHEMA,
        "receipt_id": str(uuid.uuid4()),
        "key_id": key_id,
        "issuer": issuer,
        "action_digest": receipt.action_digest,
        "policy_version": receipt.policy_version,
        "approved_by": receipt.approved_by,
        "consumed_at": _timestamp(receipt.consumed_at),
        "expires_at": _timestamp(receipt.expires_at),
    }
    signature = private_key.sign(_canonical_json(payload))
    encoded = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
    return SignedApprovalReceipt(**payload, signature=encoded)


def verify_signed_approval_receipt(
    signed: SignedApprovalReceipt,
    *,
    trusted_public_keys: dict[str, Any],
    expected_issuer: str | None = None,
) -> bool:
    """Verify signature and key/issuer trust using a key-id registry.

    Values may be Ed25519PublicKey instances or raw 32-byte public keys.
    Unknown keys and invalid signatures return False. The caller owns key
    distribution, revocation, and rotation policy.
    """
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise ImportError("Ed25519 verification requires agentproof[signing]") from exc

    if signed.schema != _SCHEMA or not signed.signature:
        return False
    if expected_issuer is not None and signed.issuer != expected_issuer:
        return False
    public_key = trusted_public_keys.get(signed.key_id)
    if public_key is None:
        return False
    if isinstance(public_key, bytes):
        try:
            public_key = Ed25519PublicKey.from_public_bytes(public_key)
        except ValueError:
            return False
    if not isinstance(public_key, Ed25519PublicKey):
        return False
    try:
        signature = base64.urlsafe_b64decode(
            signed.signature + "=" * (-len(signed.signature) % 4)
        )
        public_key.verify(signature, _canonical_json(signed.payload()))
    except (InvalidSignature, ValueError):
        return False
    return True
