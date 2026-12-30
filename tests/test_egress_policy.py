from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from agentproof.egress_policy import (
    EgressPolicyError,
    EgressTarget,
    GatewayCapability,
    normalize_hostname,
    validate_public_dns_answers,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("WWW.Example.COM", "www.example.com"),
        ("www.example.com.", "www.example.com"),
        ("bücher.example", "xn--bcher-kva.example"),
    ],
)
def test_hostname_is_canonicalized(value: str, expected: str) -> None:
    assert normalize_hostname(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        " www.example.com",
        "https://www.example.com",
        "www.example.com:443",
        "user@www.example.com",
        "www.example.com..",
        "localhost",
        "127.0.0.1",
        "[::1]",
    ],
)
def test_invalid_hostname_is_rejected(value: str) -> None:
    with pytest.raises(EgressPolicyError):
        normalize_hostname(value)


def test_dns_answer_set_is_sorted_deduplicated_and_public() -> None:
    assert validate_public_dns_answers(["1.1.1.1", "8.8.8.8", "1.1.1.1"]) == (
        "1.1.1.1",
        "8.8.8.8",
    )


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "192.168.1.1",
        "224.0.0.1",
        "239.255.255.250",
        "::1",
        "fc00::1",
        "fe80::1",
        "ff02::1",
        "ff05::1",
        "2001:db8::1",
        "::ffff:8.8.8.8",
        "::ffff:808:808",
    ],
)
def test_non_public_dns_answer_is_rejected(address: str) -> None:
    with pytest.raises(EgressPolicyError, match="non-public"):
        validate_public_dns_answers([address])


def test_mixed_public_and_private_dns_answers_fail_closed() -> None:
    with pytest.raises(EgressPolicyError, match="non-public"):
        validate_public_dns_answers(["8.8.8.8", "10.0.0.5"])


def test_empty_or_invalid_dns_answer_set_is_rejected() -> None:
    with pytest.raises(EgressPolicyError):
        validate_public_dns_answers([])
    with pytest.raises(EgressPolicyError):
        validate_public_dns_answers(["not-an-ip"])


def test_target_requires_exact_allowlist_and_https_port() -> None:
    target = EgressTarget.from_resolution(
        "WWW.Example.COM.",
        ["8.8.8.8"],
        allowed_hosts=["www.example.com"],
    )
    assert target.hostname == "www.example.com"
    assert target.pinned_addresses == ("8.8.8.8",)
    with pytest.raises(EgressPolicyError, match="allowlist"):
        EgressTarget.from_resolution(
            "sub.example.com",
            ["8.8.8.8"],
            allowed_hosts=["example.com"],
        )
    with pytest.raises(EgressPolicyError, match="443"):
        EgressTarget.from_resolution(
            "www.example.com",
            ["8.8.8.8"],
            allowed_hosts=["www.example.com"],
            port=8443,
        )



@pytest.mark.parametrize(
    "target",
    [
        EgressTarget("WWW.EXAMPLE.COM", 443, ("8.8.8.8",)),
        EgressTarget("www.example.com", 8443, ("8.8.8.8",)),
        EgressTarget("www.example.com", 443, ("10.0.0.1",)),
        EgressTarget("www.example.com", 443, ["8.8.8.8"]),
    ],
)
def test_capability_issue_rejects_directly_constructed_invalid_target(
    target: EgressTarget,
) -> None:
    with pytest.raises(EgressPolicyError):
        GatewayCapability.issue(
            signing_key=b"x" * 32,
            tenant_id="tenant-a",
            run_id="run-1",
            policy_revision="policy-7",
            target=target,
        )


def test_capability_is_bound_to_tenant_run_policy_and_expiry() -> None:
    now = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    target = EgressTarget.from_resolution(
        "www.example.com",
        ["8.8.8.8"],
        allowed_hosts=["www.example.com"],
    )
    capability = GatewayCapability.issue(
        signing_key=b"x" * 32,
        tenant_id="tenant-a",
        run_id="run-1",
        policy_revision="policy-7",
        target=target,
        ttl_seconds=30,
        now=now,
    )
    capability.verify(
        signing_key=b"x" * 32,
        tenant_id="tenant-a",
        run_id="run-1",
        policy_revision="policy-7",
        now=now + timedelta(seconds=29),
    )
    with pytest.raises(EgressPolicyError, match="identity"):
        capability.verify(
            signing_key=b"x" * 32,
            tenant_id="tenant-b",
            run_id="run-1",
            policy_revision="policy-7",
            now=now,
        )
    with pytest.raises(EgressPolicyError, match="expired"):
        capability.verify(
            signing_key=b"x" * 32,
            tenant_id="tenant-a",
            run_id="run-1",
            policy_revision="policy-7",
            now=now + timedelta(seconds=30),
        )


def test_capability_detects_tampering_and_requires_strong_key() -> None:
    now = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    target = EgressTarget.from_resolution(
        "www.example.com",
        ["8.8.8.8"],
        allowed_hosts=["www.example.com"],
    )
    with pytest.raises(ValueError, match="32 bytes"):
        GatewayCapability.issue(
            signing_key=b"short",
            tenant_id="tenant-a",
            run_id="run-1",
            policy_revision="policy-7",
            target=target,
            now=now,
        )
    capability = GatewayCapability.issue(
        signing_key=b"x" * 32,
        tenant_id="tenant-a",
        run_id="run-1",
        policy_revision="policy-7",
        target=target,
        now=now,
    )
    tampered = replace(capability, hostname="evil.example")
    with pytest.raises(EgressPolicyError, match="signature"):
        tampered.verify(
            signing_key=b"x" * 32,
            tenant_id="tenant-a",
            run_id="run-1",
            policy_revision="policy-7",
            now=now,
        )



def test_capability_rejects_naive_expiry_even_with_recomputed_signature() -> None:
    now = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    target = EgressTarget.from_resolution(
        "www.example.com",
        ["8.8.8.8"],
        allowed_hosts=["www.example.com"],
    )
    capability = GatewayCapability.issue(
        signing_key=b"x" * 32,
        tenant_id="tenant-a",
        run_id="run-1",
        policy_revision="policy-7",
        target=target,
        now=now,
    )
    tampered = replace(capability, expires_at=datetime(2026, 12, 8, 9, 1))
    with pytest.raises(EgressPolicyError, match="timezone-aware"):
        tampered.verify(
            signing_key=b"x" * 32,
            tenant_id="tenant-a",
            run_id="run-1",
            policy_revision="policy-7",
            now=now,
        )


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"pinned_addresses": ("10.0.0.1",)}, "pinned addresses"),
        ({"hostname": "WWW.EXAMPLE.COM"}, "not canonical"),
        ({"port": 8443}, "fields are invalid"),
        ({"nonce": ""}, "fields are invalid"),
    ],
)
def test_capability_rejects_invalid_directly_constructed_fields(
    changes: dict[str, object], message: str
) -> None:
    now = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    target = EgressTarget.from_resolution(
        "www.example.com",
        ["8.8.8.8"],
        allowed_hosts=["www.example.com"],
    )
    capability = GatewayCapability.issue(
        signing_key=b"x" * 32,
        tenant_id="tenant-a",
        run_id="run-1",
        policy_revision="policy-7",
        target=target,
        now=now,
    )
    tampered = replace(capability, **changes)
    with pytest.raises(EgressPolicyError, match=message):
        tampered.verify(
            signing_key=b"x" * 32,
            tenant_id="tenant-a",
            run_id="run-1",
            policy_revision="policy-7",
            now=now,
        )


def test_capability_verification_rejects_weak_signing_key() -> None:
    now = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    target = EgressTarget.from_resolution(
        "www.example.com",
        ["8.8.8.8"],
        allowed_hosts=["www.example.com"],
    )
    capability = GatewayCapability.issue(
        signing_key=b"x" * 32,
        tenant_id="tenant-a",
        run_id="run-1",
        policy_revision="policy-7",
        target=target,
        now=now,
    )
    with pytest.raises(ValueError, match="32 bytes"):
        capability.verify(
            signing_key=b"short",
            tenant_id="tenant-a",
            run_id="run-1",
            policy_revision="policy-7",
            now=now,
        )
