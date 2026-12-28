from __future__ import annotations

import socket
import ssl

import pytest

from agentproof.egress_gateway import EgressGateway, EgressGatewayError, _system_resolver


class FakeCapabilityStore:
    def __init__(self) -> None:
        self.consumed = []

    def consume(self, capability, **kwargs) -> None:
        self.consumed.append((capability, kwargs))


class FakeRawSocket:
    def __init__(self, *, fail_connect: bool = False) -> None:
        self.fail_connect = fail_connect
        self.timeout = None
        self.destination = None
        self.closed = False

    def settimeout(self, value) -> None:
        self.timeout = value

    def connect(self, address) -> None:
        self.destination = address
        if self.fail_connect:
            raise OSError("simulated connect failure")

    def close(self) -> None:
        self.closed = True


class FakeTLSContext:
    check_hostname = True
    verify_mode = ssl.CERT_REQUIRED
    minimum_version = ssl.TLSVersion.TLSv1_2

    def __init__(self) -> None:
        self.calls = []

    def wrap_socket(self, raw_socket, *, server_hostname):
        self.calls.append((raw_socket, server_hostname))
        return ("verified-tls", raw_socket, server_hostname)


def make_gateway(*, answers, raw_sockets=None, store=None, tls_context=None):
    store = store or FakeCapabilityStore()
    context = tls_context or FakeTLSContext()
    sockets = list(raw_sockets or [])

    def socket_factory(family, socktype):
        assert store.consumed, "nonce must be durably consumed before socket creation"
        assert socktype == socket.SOCK_STREAM
        return sockets.pop(0)

    gateway = EgressGateway(
        signing_key=b"g" * 32,
        capability_store=store,
        resolver=lambda _hostname: answers,
        tls_context=context,
        socket_factory=socket_factory,
        connect_timeout=2.5,
    )
    return gateway, store, context


def test_gateway_connects_to_pinned_numeric_ip_and_uses_hostname_for_tls() -> None:
    raw = FakeRawSocket()
    gateway, store, context = make_gateway(
        answers=["8.8.8.8"], raw_sockets=[raw]
    )

    result = gateway.connect(
        "WWW.Example.COM.",
        allowed_hosts=["www.example.com"],
        tenant_id="tenant-1",
        run_id="run-1",
        policy_revision="policy-3",
    )

    assert result == ("verified-tls", raw, "www.example.com")
    assert raw.destination == ("8.8.8.8", 443)
    assert raw.timeout == 2.5
    assert context.calls == [(raw, "www.example.com")]
    assert len(store.consumed) == 1
    capability, binding = store.consumed[0]
    assert capability.hostname == "www.example.com"
    assert capability.pinned_addresses == ("8.8.8.8",)
    assert binding["tenant_id"] == "tenant-1"
    assert binding["run_id"] == "run-1"


def test_gateway_rejects_mixed_public_and_private_dns_before_consumption() -> None:
    gateway, store, _context = make_gateway(
        answers=["8.8.8.8", "10.0.0.7"], raw_sockets=[]
    )

    with pytest.raises(EgressGatewayError, match="authorization"):
        gateway.connect(
            "www.example.com",
            allowed_hosts=["www.example.com"],
            tenant_id="tenant-1",
            run_id="run-1",
            policy_revision="policy-3",
        )

    assert store.consumed == []


def test_gateway_rejects_host_outside_exact_allowlist_before_dns() -> None:
    resolver_called = False

    def resolver(_hostname):
        nonlocal resolver_called
        resolver_called = True
        return ["8.8.8.8"]

    store = FakeCapabilityStore()
    gateway = EgressGateway(
        signing_key=b"g" * 32,
        capability_store=store,
        resolver=resolver,
        tls_context=FakeTLSContext(),
        socket_factory=lambda *_args: pytest.fail("socket must not be opened"),
    )

    with pytest.raises(EgressGatewayError, match="authorization"):
        gateway.connect(
            "sub.example.com",
            allowed_hosts=["example.com"],
            tenant_id="tenant-1",
            run_id="run-1",
            policy_revision="policy-3",
        )

    assert resolver_called is False
    assert store.consumed == []


def test_gateway_uses_only_validated_ipv6_numeric_destination() -> None:
    raw = FakeRawSocket()
    gateway, _store, _context = make_gateway(
        answers=["2606:4700:4700::1111"], raw_sockets=[raw]
    )

    gateway.connect(
        "www.example.com",
        allowed_hosts=["www.example.com"],
        tenant_id="tenant-1",
        run_id="run-1",
        policy_revision="policy-3",
    )

    assert raw.destination == ("2606:4700:4700::1111", 443, 0, 0)


def test_gateway_fails_over_only_within_the_signed_address_set() -> None:
    first = FakeRawSocket(fail_connect=True)
    second = FakeRawSocket()
    gateway, store, context = make_gateway(
        answers=["8.8.4.4", "8.8.8.8"],
        raw_sockets=[first, second],
    )

    result = gateway.connect(
        "www.example.com",
        allowed_hosts=["www.example.com"],
        tenant_id="tenant-1",
        run_id="run-1",
        policy_revision="policy-3",
    )

    assert first.closed is True
    assert first.destination == ("8.8.4.4", 443)
    assert second.destination == ("8.8.8.8", 443)
    assert result == ("verified-tls", second, "www.example.com")
    assert len(store.consumed) == 1
    assert len(context.calls) == 1


def test_gateway_does_not_retry_tls_certificate_failures() -> None:
    class FailingTLSContext(FakeTLSContext):
        def wrap_socket(self, raw_socket, *, server_hostname):
            raise ssl.SSLCertVerificationError("bad certificate")

    first = FakeRawSocket()
    second = FakeRawSocket()
    gateway, store, _context = make_gateway(
        answers=["8.8.4.4", "8.8.8.8"],
        raw_sockets=[first, second],
        tls_context=FailingTLSContext(),
    )

    with pytest.raises(ssl.SSLCertVerificationError):
        gateway.connect(
            "www.example.com",
            allowed_hosts=["www.example.com"],
            tenant_id="tenant-1",
            run_id="run-1",
            policy_revision="policy-3",
        )

    assert first.closed is True
    assert second.destination is None
    assert len(store.consumed) == 1


def test_gateway_requires_a_verifying_tls_context() -> None:
    class InsecureTLSContext:
        check_hostname = False
        verify_mode = ssl.CERT_NONE

    with pytest.raises(ValueError, match="verify certificates"):
        EgressGateway(
            signing_key=b"g" * 32,
            capability_store=FakeCapabilityStore(),
            resolver=lambda _hostname: ["8.8.8.8"],
            tls_context=InsecureTLSContext(),
        )


@pytest.mark.parametrize("timeout", [0, -1, 31, float("inf"), True])
def test_gateway_rejects_invalid_connect_timeout(timeout) -> None:
    with pytest.raises(ValueError, match="connect_timeout"):
        EgressGateway(
            signing_key=b"g" * 32,
            capability_store=FakeCapabilityStore(),
            resolver=lambda _hostname: ["8.8.8.8"],
            tls_context=FakeTLSContext(),
            connect_timeout=timeout,
        )


def test_system_resolver_rejects_non_text_ip_address(monkeypatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (12345, 443))
        ],
    )

    with pytest.raises(OSError, match="non-text IP address"):
        _system_resolver("www.example.com")



def test_gateway_rejects_tls_context_below_tls_1_2() -> None:
    class LegacyTLSContext(FakeTLSContext):
        minimum_version = ssl.TLSVersion.TLSv1

    with pytest.raises(ValueError, match="TLS 1.2 or newer"):
        EgressGateway(
            signing_key=b"g" * 32,
            capability_store=FakeCapabilityStore(),
            resolver=lambda _hostname: ["8.8.8.8"],
            tls_context=LegacyTLSContext(),
        )


def test_gateway_closes_socket_when_tls_adapter_raises_unexpected_error() -> None:
    class BrokenTLSContext(FakeTLSContext):
        def wrap_socket(self, raw_socket, *, server_hostname):
            raise RuntimeError("simulated adapter failure")

    raw = FakeRawSocket()
    gateway, store, _context = make_gateway(
        answers=["8.8.8.8"],
        raw_sockets=[raw],
        tls_context=BrokenTLSContext(),
    )

    with pytest.raises(RuntimeError, match="adapter failure"):
        gateway.connect(
            "www.example.com",
            allowed_hosts=["www.example.com"],
            tenant_id="tenant-1",
            run_id="run-1",
            policy_revision="policy-3",
        )

    assert raw.closed is True
    assert len(store.consumed) == 1
