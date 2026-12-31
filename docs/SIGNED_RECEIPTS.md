# Signed approval receipts

AgentProof can wrap a successfully consumed ApprovalReceipt in an Ed25519-signed portable artifact.

A valid signature proves that the issuer signed the following claims:
- a specific action digest;
- a specific policy version;
- the recorded approver identifier;
- the recorded approval-consumption timestamp;
- the original grant expiry;
- the issuer and signing-key identifier.

**It does not prove that the tool was executed.** Execution evidence requires a separate trusted execution record emitted by the component that actually performs the side effect.

## Install

~~~bash
pip install "agentproof[signing]"
~~~

## Sign after successful consumption

Only sign a receipt returned by ApprovalManager.consume; do not manufacture one from a pending grant.

~~~python
from agentproof import sign_approval_receipt

signed = sign_approval_receipt(
    consumed_receipt,
    private_key=ed25519_private_key,
    key_id="agentproof-prod-2026-01",
    issuer="https://security.example.com",
)

portable_json = signed.to_json()
~~~

The example assumes the application has securely loaded an Ed25519 private key. Keep private keys in a KMS/HSM or secret manager. Never ship a signing key to an agent, browser, or client.

## Verify in another service

~~~python
from agentproof import verify_signed_approval_receipt

valid = verify_signed_approval_receipt(
    signed_receipt,
    trusted_public_keys={
        "agentproof-prod-2026-01": trusted_ed25519_public_key,
    },
    expected_issuer="https://security.example.com",
)
if not valid:
    raise PermissionError("Untrusted or modified approval receipt")
~~~

The verifier accepts a mapping from key ID to Ed25519 public-key objects or raw 32-byte public keys. Unknown key IDs, issuer mismatches, malformed signatures, and altered signed claims fail closed.

## Key rotation

Publish the new public key under a new key ID before issuing receipts with the new private key. During a transition, verifiers may trust both the old and new key IDs. Remove the old key only after the required verification/retention window and your incident-response policy allow it. Keep a revocation mechanism outside the SDK for compromised keys.

## Security boundaries

- The signer must receive a receipt returned by successful token consumption.
- The host application remains responsible for authenticating the approver and authorizing the action.
- Re-evaluate the current policy immediately before executing the action.
- The verifier's public-key registry and expected issuer are trust inputs; distribute them securely.
- The SDK does not implement KMS/HSM integration, key discovery, certificate chains, revocation feeds, or key rotation automation.
- A signed consumed-approval receipt is not a signed execution receipt and must not be presented as proof of completed side effects.
- The signature covers a versioned canonical JSON payload. Preserve the schema and key ID when storing or forwarding receipts.
