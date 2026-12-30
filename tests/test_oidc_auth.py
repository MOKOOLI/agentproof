from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from agentproof.marketplace_api import MarketplaceIdentity
from agentproof.oidc_auth import AuthenticationError, OIDCAuthenticator


class FakeRequest:
    def __init__(self, authorization: str | None) -> None:
        self.headers = {} if authorization is None else {"authorization": authorization}


class FakeJwksClient:
    def __init__(self) -> None:
        self.tokens: list[str] = []

    def get_signing_key_from_jwt(self, token: str) -> SimpleNamespace:
        self.tokens.append(token)
        return SimpleNamespace(key="verified-public-key")


def install_fake_jwt(monkeypatch, claims: dict[str, object]) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    def decode(token: str, key: str, **kwargs: object) -> dict[str, object]:
        calls.append({"token": token, "key": key, **kwargs})
        return claims

    monkeypatch.setitem(sys.modules, "jwt", SimpleNamespace(decode=decode))
    return calls


def valid_claims(**overrides: object) -> dict[str, object]:
    return {
        "iss": "https://identity.example.test/",
        "aud": "agentproof-api",
        "sub": "user-123",
        "iat": 1_700_000_000,
        "exp": 1_700_003_600,
        "tenant_id": "attacker-tenant",
        "roles": ["admin"],
        **overrides,
    }


def make_authenticator(
    resolver,
    *,
    jwks_client=None,
    max_token_bytes: int = 16_384,
) -> OIDCAuthenticator:
    return OIDCAuthenticator(
        issuer="https://identity.example.test/",
        audience="agentproof-api",
        jwks_url="https://identity.example.test/.well-known/jwks.json",
        membership_resolver=resolver,
        jwks_client=jwks_client or FakeJwksClient(),
        max_token_bytes=max_token_bytes,
    )


def test_oidc_authenticator_uses_verified_subject_and_server_membership(monkeypatch) -> None:
    jwks = FakeJwksClient()
    calls = install_fake_jwt(monkeypatch, valid_claims())
    membership_calls: list[tuple[str, str]] = []
    expected = MarketplaceIdentity(
        user_id="user-123",
        publisher_id="publisher-from-database",
        tenant_id="tenant-from-database",
        roles=("publisher",),
    )

    def membership(issuer: str, subject: str) -> MarketplaceIdentity:
        membership_calls.append((issuer, subject))
        return expected

    auth = make_authenticator(membership, jwks_client=jwks)
    actual = asyncio.run(auth(FakeRequest("Bearer signed.jwt.token")))

    assert actual == expected
    assert membership_calls == [("https://identity.example.test/", "user-123")]
    assert jwks.tokens == ["signed.jwt.token"]
    assert calls[0]["algorithms"] == ["RS256", "ES256"]
    assert calls[0]["audience"] == "agentproof-api"
    assert calls[0]["issuer"] == "https://identity.example.test/"
    assert calls[0]["options"] == {
        "require": ["exp", "iat", "sub", "iss", "aud"],
        "verify_signature": True,
        "verify_exp": True,
        "verify_iat": True,
        "verify_iss": True,
        "verify_aud": True,
    }


def test_oidc_authenticator_supports_async_membership_resolver(monkeypatch) -> None:
    install_fake_jwt(monkeypatch, valid_claims())
    expected = MarketplaceIdentity(
        user_id="user-123", tenant_id="tenant-live", roles=("viewer",)
    )

    async def membership(_issuer: str, _subject: str) -> MarketplaceIdentity:
        return expected

    assert asyncio.run(
        make_authenticator(membership)(FakeRequest("Bearer token"))
    ) == expected


@pytest.mark.parametrize(
    "header",
    [None, "Basic token", "Bearer", "Bearer  token", "Bearer token ", "Bearer token extra"],
)
def test_oidc_authenticator_rejects_malformed_authorization_header(header) -> None:
    auth = make_authenticator(lambda _issuer, _subject: None)
    with pytest.raises(AuthenticationError):
        asyncio.run(auth(FakeRequest(header)))


def test_oidc_authenticator_rejects_missing_membership(monkeypatch) -> None:
    install_fake_jwt(monkeypatch, valid_claims())
    auth = make_authenticator(lambda _issuer, _subject: None)
    with pytest.raises(AuthenticationError, match="membership"):
        asyncio.run(auth(FakeRequest("Bearer token")))


def test_oidc_authenticator_rejects_membership_subject_mismatch(monkeypatch) -> None:
    install_fake_jwt(monkeypatch, valid_claims())
    auth = make_authenticator(
        lambda _issuer, _subject: MarketplaceIdentity(
            user_id="different-user", tenant_id="tenant-1", roles=("viewer",)
        )
    )
    with pytest.raises(AuthenticationError, match="membership"):
        asyncio.run(auth(FakeRequest("Bearer token")))


def test_oidc_authenticator_rejects_invalid_token_and_does_not_resolve_membership(monkeypatch) -> None:
    class BrokenJwks:
        def get_signing_key_from_jwt(self, _token: str) -> object:
            raise ValueError("signature key unavailable")

    monkeypatch.setitem(sys.modules, "jwt", SimpleNamespace(decode=lambda *_a, **_k: {}))
    called = False

    def membership(_issuer: str, _subject: str) -> None:
        nonlocal called
        called = True
        return None

    auth = make_authenticator(membership, jwks_client=BrokenJwks())
    with pytest.raises(AuthenticationError, match="Invalid or expired"):
        asyncio.run(auth(FakeRequest("Bearer token")))
    assert called is False


def test_oidc_authenticator_rejects_token_lifetime_above_configured_max(monkeypatch) -> None:
    install_fake_jwt(monkeypatch, valid_claims(exp=1_700_010_000))
    auth = make_authenticator(lambda _issuer, _subject: None)
    with pytest.raises(AuthenticationError, match="lifetime"):
        asyncio.run(auth(FakeRequest("Bearer token")))


def test_oidc_authenticator_rejects_oversized_token_before_jwks_lookup(monkeypatch) -> None:
    jwks = FakeJwksClient()
    install_fake_jwt(monkeypatch, valid_claims())
    auth = make_authenticator(lambda _issuer, _subject: None, jwks_client=jwks, max_token_bytes=512)
    with pytest.raises(AuthenticationError):
        asyncio.run(auth(FakeRequest("Bearer " + "x" * 600)))
    assert jwks.tokens == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"issuer": "http://identity.example.test"},
        {"jwks_url": "http://identity.example.test/jwks"},
        {"algorithms": ("none",)},
        {"algorithms": ("HS256",)},
        {"algorithms": ("RS256", "RS256")},
        {"leeway_seconds": True},
        {"max_token_lifetime_seconds": 30},
    ],
)
def test_oidc_authenticator_rejects_unsafe_configuration(overrides) -> None:
    options = {
        "issuer": "https://identity.example.test/",
        "audience": "agentproof-api",
        "jwks_url": "https://identity.example.test/jwks",
        "membership_resolver": lambda _issuer, _subject: None,
        "jwks_client": FakeJwksClient(),
    }
    options.update(overrides)
    with pytest.raises(ValueError):
        OIDCAuthenticator(**options)
