"""Pure policy primitives for a future per-job browser egress gateway.

This module does not open sockets, perform DNS, or enforce host firewall rules.
The deployment adapter must resolve DNS from the gateway, pass the complete
answer set here, pin the returned addresses for the connection, and enforce
single-use capability consumption in durable storage.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


class EgressPolicyError(ValueError):
    """Raised when a requested egress target violates gateway policy."""


def normalize_hostname(value: str) -> str:
    """Return a canonical IDNA ASCII hostname; reject URLs and IP literals."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise EgressPolicyError("hostname must be a non-empty trimmed string")
    if any(char in value for char in "/\\?#@:%") or any(ord(c) < 33 for c in value):
        raise EgressPolicyError("hostname must not contain URL components or ports")
    candidate = value[:-1] if value.endswith(".") else value
    if not candidate or candidate.endswith("."):
        raise EgressPolicyError("hostname has an invalid trailing-dot form")
    try:
        ascii_host = candidate.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise EgressPolicyError("hostname is not valid IDNA") from exc
    if len(ascii_host) > 253:
        raise EgressPolicyError("hostname exceeds 253 characters")
    labels = ascii_host.split(".")
    if len(labels) < 2 or any(
        not label
        or len(label) > 63
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
        for label in labels
    ):
        raise EgressPolicyError("hostname is not a valid fully-qualified DNS name")
    try:
        ipaddress.ip_address(ascii_host)
    except ValueError:
        return ascii_host
    raise EgressPolicyError("IP literals are not accepted as hostnames")


def _validate_target(target: EgressTarget) -> None:
    """Reject targets constructed directly without the validated factory."""
    if not isinstance(target, EgressTarget):
        raise EgressPolicyError("target must be an EgressTarget")
    if not isinstance(target.hostname, str) or normalize_hostname(target.hostname) != target.hostname:
        raise EgressPolicyError("target hostname must be canonical")
    if isinstance(target.port, bool) or target.port != 443:
        raise EgressPolicyError("only HTTPS port 443 is permitted")
    if not isinstance(target.pinned_addresses, tuple):
        raise EgressPolicyError("target pinned addresses must be a canonical tuple")
    try:
        validated = validate_public_dns_answers(target.pinned_addresses)
    except (TypeError, EgressPolicyError) as exc:
        raise EgressPolicyError("target pinned addresses are invalid") from exc
    if validated != target.pinned_addresses:
        raise EgressPolicyError("target pinned addresses are not canonical")


def validate_public_dns_answers(addresses: Iterable[str]) -> tuple[str, ...]:
    """Reject empty or mixed DNS sets; every A/AAAA answer must be globally routable."""
    parsed: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    for value in addresses:
        try:
            address = ipaddress.ip_address(value)
        except (TypeError, ValueError) as exc:
            raise EgressPolicyError("resolver returned an invalid IP address") from exc
        # IPv4-mapped IPv6 addresses create an alternate representation of an
        # IPv4 destination. Reject them even when the embedded IPv4 address is
        # globally routable so every permitted destination has one canonical
        # address family and cannot exploit downstream IPv4/IPv6 policy drift.
        mapped_ipv4 = (
            isinstance(address, ipaddress.IPv6Address)
            and address.ipv4_mapped is not None
        )
        # Python ipaddress currently reports multicast ranges as is_global.
        # They are never valid unicast egress destinations, so reject them
        # explicitly rather than relying on is_global alone.
        if not address.is_global or address.is_multicast or mapped_ipv4:
            raise EgressPolicyError("DNS answer includes a non-public or special-use IP")
        parsed.add(address)
    if not parsed:
        raise EgressPolicyError("DNS resolution returned no addresses")
    return tuple(sorted((str(item) for item in parsed), key=lambda item: (":" in item, item)))


@dataclass(frozen=True, slots=True)
class EgressTarget:
    """A validated hostname and the exact public IP set to pin for one connection."""

    hostname: str
    port: int
    pinned_addresses: tuple[str, ...]

    @classmethod
    def from_resolution(
        cls,
        hostname: str,
        addresses: Iterable[str],
        *,
        allowed_hosts: Iterable[str],
        port: int = 443,
    ) -> EgressTarget:
        normalized = normalize_hostname(hostname)
        allowed = {normalize_hostname(item) for item in allowed_hosts}
        if normalized not in allowed:
            raise EgressPolicyError("hostname is not in the exact job allowlist")
        if isinstance(port, bool) or port != 443:
            raise EgressPolicyError("only HTTPS port 443 is permitted")
        return cls(
            hostname=normalized,
            port=443,
            pinned_addresses=validate_public_dns_answers(addresses),
        )


@dataclass(frozen=True, slots=True)
class GatewayCapability:
    """Short-lived HMAC-authenticated capability bound to one job and target."""

    tenant_id: str
    run_id: str
    policy_revision: str
    hostname: str
    port: int
    pinned_addresses: tuple[str, ...]
    expires_at: datetime
    nonce: str
    signature: str

    @staticmethod
    def _payload(
        tenant_id: str,
        run_id: str,
        policy_revision: str,
        target: EgressTarget,
        expires_at: datetime,
        nonce: str,
    ) -> bytes:
        return json.dumps(
            {
                "tenant_id": tenant_id,
                "run_id": run_id,
                "policy_revision": policy_revision,
                "hostname": target.hostname,
                "port": target.port,
                "pinned_addresses": list(target.pinned_addresses),
                "expires_at": expires_at.astimezone(UTC).isoformat(),
                "nonce": nonce,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def issue(
        cls,
        *,
        signing_key: bytes,
        tenant_id: str,
        run_id: str,
        policy_revision: str,
        target: EgressTarget,
        ttl_seconds: int = 60,
        now: datetime | None = None,
    ) -> GatewayCapability:
        if not isinstance(signing_key, bytes) or len(signing_key) < 32:
            raise ValueError("signing_key must contain at least 32 bytes")
        _validate_target(target)
        if not tenant_id or not run_id or not policy_revision:
            raise ValueError("tenant, run, and policy revision are required")
        if isinstance(ttl_seconds, bool) or not 1 <= ttl_seconds <= 300:
            raise ValueError("capability TTL must be between 1 and 300 seconds")
        issued_at = now or datetime.now(UTC)
        if issued_at.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        expires_at = issued_at.astimezone(UTC) + timedelta(seconds=ttl_seconds)
        nonce = secrets.token_urlsafe(24)
        payload = cls._payload(
            tenant_id, run_id, policy_revision, target, expires_at, nonce
        )
        signature = hmac.new(signing_key, payload, hashlib.sha256).hexdigest()
        return cls(
            tenant_id=tenant_id,
            run_id=run_id,
            policy_revision=policy_revision,
            hostname=target.hostname,
            port=target.port,
            pinned_addresses=target.pinned_addresses,
            expires_at=expires_at,
            nonce=nonce,
            signature=signature,
        )

    def verify(
        self,
        *,
        signing_key: bytes,
        tenant_id: str,
        run_id: str,
        policy_revision: str,
        now: datetime | None = None,
    ) -> None:
        """Verify integrity, exact job binding, revision, and expiry.

        This does not provide replay prevention. The gateway must atomically
        consume (tenant_id, run_id, nonce) once before opening a tunnel.
        """
        current = now or datetime.now(UTC)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        if not isinstance(signing_key, bytes) or len(signing_key) < 32:
            raise ValueError("signing_key must contain at least 32 bytes")
        if (
            self.tenant_id != tenant_id
            or self.run_id != run_id
            or self.policy_revision != policy_revision
        ):
            raise EgressPolicyError("capability identity or policy revision mismatch")
        if (
            not isinstance(self.expires_at, datetime)
            or self.expires_at.tzinfo is None
            or self.expires_at.utcoffset() is None
        ):
            raise EgressPolicyError("capability expiry must be timezone-aware")
        if current.astimezone(UTC) >= self.expires_at.astimezone(UTC):
            raise EgressPolicyError("capability has expired")
        if (
            not self.tenant_id
            or not self.run_id
            or not self.policy_revision
            or not self.nonce
            or isinstance(self.port, bool)
            or self.port != 443
        ):
            raise EgressPolicyError("capability fields are invalid")
        if normalize_hostname(self.hostname) != self.hostname:
            raise EgressPolicyError("capability hostname is not canonical")
        try:
            validated_addresses = validate_public_dns_answers(self.pinned_addresses)
        except EgressPolicyError as exc:
            raise EgressPolicyError("capability pinned addresses are invalid") from exc
        if validated_addresses != self.pinned_addresses:
            raise EgressPolicyError("capability pinned addresses are not canonical")
        target = EgressTarget(self.hostname, self.port, self.pinned_addresses)
        payload = self._payload(
            self.tenant_id,
            self.run_id,
            self.policy_revision,
            target,
            self.expires_at,
            self.nonce,
        )
        expected = hmac.new(signing_key, payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, self.signature):
            raise EgressPolicyError("capability signature is invalid")
