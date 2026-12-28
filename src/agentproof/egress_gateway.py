"""Narrow, pinned-IP TLS egress connector for isolated browser workers.

This module is deliberately not an HTTP proxy. It opens one TLS connection to
one exact allowlisted hostname, using only the complete public DNS answer set
resolved by the gateway itself. The caller must not replace the returned
socket with a separately resolving HTTP client.
"""
from __future__ import annotations

import ipaddress
import math
import socket
import ssl
from collections.abc import Callable, Iterable
from typing import Protocol

from agentproof.egress_policy import (
    EgressPolicyError,
    EgressTarget,
    GatewayCapability,
    normalize_hostname,
)


class EgressCapabilityStore(Protocol):
    """Durably consumes a capability nonce before any network side effect."""

    def consume(
        self,
        capability: GatewayCapability,
        *,
        signing_key: bytes,
        tenant_id: str,
        run_id: str,
        policy_revision: str,
    ) -> None: ...


Resolver = Callable[[str], Iterable[str]]
SocketFactory = Callable[[int, int], socket.socket]


class EgressGatewayError(RuntimeError):
    """Raised when the gateway cannot safely establish a pinned TLS connection."""


def _system_resolver(hostname: str) -> tuple[str, ...]:
    """Resolve A/AAAA records locally and return every address in the answer set."""
    records = socket.getaddrinfo(
        hostname,
        443,
        family=socket.AF_UNSPEC,
        type=socket.SOCK_STREAM,
        proto=socket.IPPROTO_TCP,
    )
    addresses: list[str] = []
    for family, _socktype, _proto, _canonname, sockaddr in records:
        if family in (socket.AF_INET, socket.AF_INET6):
            address = sockaddr[0]
            if not isinstance(address, str):
                raise OSError("system resolver returned a non-text IP address")
            addresses.append(address)
    return tuple(addresses)


class EgressGateway:
    """Resolve, authorize, consume, and connect to one exact HTTPS destination.

    The resolver, nonce store, and socket factory are injectable for testing.
    Production callers should use the defaults and supply a durable
    PostgresEgressCapabilityStore. A successful call returns a verified TLS
    socket whose peer IP is one of the gateway-resolved and signed addresses.
    """

    def __init__(
        self,
        *,
        signing_key: bytes,
        capability_store: EgressCapabilityStore,
        resolver: Resolver = _system_resolver,
        tls_context: ssl.SSLContext | None = None,
        socket_factory: SocketFactory = socket.socket,
        connect_timeout: float = 5.0,
    ) -> None:
        if not isinstance(signing_key, bytes) or len(signing_key) < 32:
            raise ValueError("signing_key must contain at least 32 bytes")
        if not callable(getattr(capability_store, "consume", None)):
            raise TypeError("capability_store must provide consume()")
        if not callable(resolver) or not callable(socket_factory):
            raise TypeError("resolver and socket_factory must be callable")
        if (
            isinstance(connect_timeout, bool)
            or not isinstance(connect_timeout, (int, float))
            or not math.isfinite(connect_timeout)
            or connect_timeout <= 0
            or connect_timeout > 30
        ):
            raise ValueError("connect_timeout must be greater than 0 and at most 30 seconds")

        context = tls_context or ssl.create_default_context()
        if (
            context.check_hostname is not True
            or context.verify_mode != ssl.CERT_REQUIRED
        ):
            raise ValueError("TLS context must verify certificates and hostnames")
        minimum_tls_version = getattr(context, "minimum_version", None)
        if (
            not isinstance(minimum_tls_version, ssl.TLSVersion)
            or minimum_tls_version < ssl.TLSVersion.TLSv1_2
        ):
            raise ValueError("TLS context must require TLS 1.2 or newer")

        self._signing_key = signing_key
        self._capability_store = capability_store
        self._resolver = resolver
        self._tls_context = context
        self._socket_factory = socket_factory
        self._connect_timeout = float(connect_timeout)

    def connect(
        self,
        hostname: str,
        *,
        allowed_hosts: Iterable[str],
        tenant_id: str,
        run_id: str,
        policy_revision: str,
    ) -> ssl.SSLSocket:
        """Open one TLS connection after gateway-side resolution and nonce use.

        All DNS answers are validated as a set. The capability is issued from
        those validated addresses and committed to the durable nonce ledger
        before the first socket is created. TCP connects use numeric IP
        literals, while TLS SNI and certificate verification use the original
        canonical hostname.
        """
        try:
            canonical_host = normalize_hostname(hostname)
            canonical_allowlist = {normalize_hostname(item) for item in allowed_hosts}
            if canonical_host not in canonical_allowlist:
                raise EgressPolicyError("hostname is not in the exact job allowlist")
            resolved = tuple(self._resolver(canonical_host))
            target = EgressTarget.from_resolution(
                canonical_host,
                resolved,
                allowed_hosts=(canonical_host,),
            )
            capability = GatewayCapability.issue(
                signing_key=self._signing_key,
                tenant_id=tenant_id,
                run_id=run_id,
                policy_revision=policy_revision,
                target=target,
                ttl_seconds=30,
            )
            self._capability_store.consume(
                capability,
                signing_key=self._signing_key,
                tenant_id=tenant_id,
                run_id=run_id,
                policy_revision=policy_revision,
            )
        except (EgressPolicyError, OSError, TypeError, ValueError) as exc:
            raise EgressGatewayError("egress destination authorization failed") from exc

        last_error: OSError | None = None
        for address_text in target.pinned_addresses:
            address = ipaddress.ip_address(address_text)
            family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
            sockaddr: tuple[object, ...]
            if address.version == 6:
                sockaddr = (address_text, 443, 0, 0)
            else:
                sockaddr = (address_text, 443)
            raw_socket: socket.socket | None = None
            try:
                raw_socket = self._socket_factory(family, socket.SOCK_STREAM)
                raw_socket.settimeout(self._connect_timeout)
                raw_socket.connect(sockaddr)  # numeric IP only; no second DNS lookup
                return self._tls_context.wrap_socket(
                    raw_socket,
                    server_hostname=target.hostname,
                )
            except ssl.SSLError:
                if raw_socket is not None:
                    raw_socket.close()
                raise
            except OSError as exc:
                last_error = exc
                if raw_socket is not None:
                    raw_socket.close()
            except Exception:
                # A custom TLS wrapper or socket adapter may raise outside the
                # standard socket/SSL exception hierarchy. Never leak the
                # connected raw socket when ownership was not transferred.
                if raw_socket is not None:
                    raw_socket.close()
                raise

        raise EgressGatewayError("all pinned destination addresses failed") from last_error
