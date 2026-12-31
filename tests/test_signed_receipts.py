from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from agentproof.approvals import ApprovalReceipt
from agentproof.signed_receipts import (
    SignedApprovalReceipt,
    sign_approval_receipt,
    verify_signed_approval_receipt,
)

def make_receipt() -> ApprovalReceipt:
    consumed = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    return ApprovalReceipt(
        action_digest="a" * 64,
        policy_version="policy-v3",
        approved_by="https://id.example|admin-42",
        consumed_at=consumed,
        expires_at=consumed + timedelta(minutes=5),
    )


def make_keys():
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    public_bytes = private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return private, public_bytes


def test_signed_receipt_serializes_and_verifies():
    private, public = make_keys()
    signed = sign_approval_receipt(
        make_receipt(), private_key=private, key_id="signing-2026-01",
        issuer="https://agentproof.example",
    )
    serialized = signed.to_json()
    restored = SignedApprovalReceipt.from_json(serialized)
    assert restored == signed
    assert verify_signed_approval_receipt(
        restored, trusted_public_keys={"signing-2026-01": public},
        expected_issuer="https://agentproof.example",
    )


def test_parser_rejects_malformed_or_unknown_fields():
    with pytest.raises(ValueError, match="valid JSON"):
        SignedApprovalReceipt.from_json("not-json")
    with pytest.raises(ValueError, match="supported schema"):
        SignedApprovalReceipt.from_json("{}")


def test_tampering_with_action_policy_or_approver_invalidates_signature():
    private, public = make_keys()
    signed = sign_approval_receipt(
        make_receipt(), private_key=private, key_id="key-1", issuer="agentproof-test"
    )
    trusted = {"key-1": public}
    assert not verify_signed_approval_receipt(
        replace(signed, action_digest="b" * 64), trusted_public_keys=trusted
    )
    assert not verify_signed_approval_receipt(
        replace(signed, policy_version="policy-v4"), trusted_public_keys=trusted
    )
    assert not verify_signed_approval_receipt(
        replace(signed, approved_by="attacker"), trusted_public_keys=trusted
    )


def test_unknown_key_wrong_issuer_and_malformed_signature_fail_closed():
    private, public = make_keys()
    signed = sign_approval_receipt(
        make_receipt(), private_key=private, key_id="key-1", issuer="trusted-issuer"
    )
    assert not verify_signed_approval_receipt(
        signed, trusted_public_keys={"old-key": public}
    )
    assert not verify_signed_approval_receipt(
        signed, trusted_public_keys={"key-1": public}, expected_issuer="different-issuer"
    )
    assert not verify_signed_approval_receipt(
        replace(signed, signature="not-base64!"), trusted_public_keys={"key-1": public}
    )


def test_key_rotation_uses_key_id_registry():
    old_private, old_public = make_keys()
    new_private, new_public = make_keys()
    old_receipt = sign_approval_receipt(
        make_receipt(), private_key=old_private, key_id="key-old", issuer="issuer"
    )
    new_receipt = sign_approval_receipt(
        make_receipt(), private_key=new_private, key_id="key-new", issuer="issuer"
    )
    trusted = {"key-old": old_public, "key-new": new_public}
    assert verify_signed_approval_receipt(old_receipt, trusted_public_keys=trusted)
    assert verify_signed_approval_receipt(new_receipt, trusted_public_keys=trusted)
    assert not verify_signed_approval_receipt(
        old_receipt, trusted_public_keys={"key-new": new_public}
    )


def test_naive_timestamps_and_expired_consumption_are_rejected():
    private, _ = make_keys()
    receipt = make_receipt()
    naive = replace(receipt, consumed_at=datetime(2026, 12, 6, 12, 0))
    with pytest.raises(ValueError, match="timezone-aware"):
        sign_approval_receipt(
            naive, private_key=private, key_id="key-1", issuer="issuer"
        )
    expired = replace(receipt, consumed_at=receipt.expires_at + timedelta(seconds=1))
    with pytest.raises(ValueError, match="after its expiry"):
        sign_approval_receipt(
            expired, private_key=private, key_id="key-1", issuer="issuer"
        )
