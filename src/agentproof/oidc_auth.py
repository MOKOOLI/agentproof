"""Generic OIDC bearer-token verification for AgentProof control-plane APIs.

This adapter verifies JWT signatures and standard OIDC claims, then resolves
user, tenant, publisher, and roles through a trusted server-side membership
callback. Authorization claims embedded in the token are deliberately not
used as tenant or role authority.
"""
from __future__ import annotations

import asyncio
import inspect
import threading
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urlparse

from agentproof.marketplace_api import MarketplaceIdentity


class AuthenticationError(PermissionError):
    """Raised when a bearer token or its server-side membership is invalid."""


MembershipResolver = Callable[
    [str, str],
    MarketplaceIdentity | None | Awaitable[MarketplaceIdentity | None],
]


class OIDCAuthenticator:
    """Verify OIDC JWT access tokens and resolve authoritative membership.

    The configured issuer, audience, and HTTPS JWKS endpoint are deployment
    trust anchors. The membership resolver must query a trusted server-side
    source; it must not copy tenant IDs or roles from token claims or request
    headers. Only RS256 and ES256 are accepted.
    """

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_url: str,
        membership_resolver: MembershipResolver,
        algorithms: tuple[str, ...] = ("RS256", "ES256"),
        leeway_seconds: int = 30,
        max_token_lifetime_seconds: int = 3600,
        max_token_bytes: int = 16_384,
        jwks_client: Any | None = None,
    ) -> None:
        for name, value in (("issuer", issuer), ("audience", audience)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        parsed = urlparse(issuer)
        if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
            raise ValueError("issuer must be an HTTPS URL without query or fragment")
        jwks = urlparse(jwks_url) if isinstance(jwks_url, str) else None
        if (
            jwks is None
            or jwks.scheme != "https"
            or not jwks.netloc
            or jwks.query
            or jwks.fragment
        ):
            raise ValueError("jwks_url must be an HTTPS URL without query or fragment")
        if not callable(membership_resolver):
            raise ValueError("membership_resolver must be callable")
        if (
            not isinstance(algorithms, tuple)
            or not algorithms
            or len(set(algorithms)) != len(algorithms)
            or any(item not in {"RS256", "ES256"} for item in algorithms)
        ):
            raise ValueError("only unique RS256 and ES256 algorithms are supported")
        for name, numeric_value, minimum, maximum in (
            ("leeway_seconds", leeway_seconds, 0, 120),
            ("max_token_lifetime_seconds", max_token_lifetime_seconds, 60, 86_400),
            ("max_token_bytes", max_token_bytes, 512, 65_536),
        ):
            if isinstance(numeric_value, bool) or not isinstance(numeric_value, int) or not minimum <= numeric_value <= maximum:
                raise ValueError(f"{name} must be between {minimum} and {maximum}")
        self.issuer = issuer
        self.audience = audience
        self.jwks_url = jwks_url
        self.membership_resolver = membership_resolver
        self.algorithms = algorithms
        self.leeway_seconds = leeway_seconds
        self.max_token_lifetime_seconds = max_token_lifetime_seconds
        self.max_token_bytes = max_token_bytes
        self._jwks_client = jwks_client
        self._jwks_lock = threading.Lock()

    def _client(self) -> Any:
        if self._jwks_client is not None:
            return self._jwks_client
        with self._jwks_lock:
            if self._jwks_client is None:
                try:
                    import jwt
                except ImportError as exc:
                    raise RuntimeError(
                        "OIDC authentication requires agentproof[auth]"
                    ) from exc
                self._jwks_client = jwt.PyJWKClient(
                    self.jwks_url,
                    cache_jwk_set=True,
                    lifespan=300,
                    timeout=5,
                )
        return self._jwks_client

    def _verify(self, token: str) -> Mapping[str, Any]:
        try:
            import jwt
        except ImportError as exc:
            raise RuntimeError(
                "OIDC authentication requires agentproof[auth]"
            ) from exc
        try:
            signing_key = self._client().get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                signing_key,
                algorithms=list(self.algorithms),
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway_seconds,
                options={
                    "require": ["exp", "iat", "sub", "iss", "aud"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_iss": True,
                    "verify_aud": True,
                },
            )
        except Exception as exc:
            raise AuthenticationError("Invalid or expired bearer token") from exc
        if not isinstance(claims, Mapping):
            raise AuthenticationError("Invalid token claims")
        subject = claims.get("sub")
        issued_at = claims.get("iat")
        expires_at = claims.get("exp")
        if not isinstance(subject, str) or not subject.strip():
            raise AuthenticationError("Token subject is missing")
        if (
            isinstance(issued_at, bool)
            or not isinstance(issued_at, (int, float))
            or isinstance(expires_at, bool)
            or not isinstance(expires_at, (int, float))
            or expires_at <= issued_at
            or expires_at - issued_at > self.max_token_lifetime_seconds
        ):
            raise AuthenticationError("Token lifetime is invalid")
        return claims

    async def __call__(self, request: Any) -> MarketplaceIdentity:
        """Authenticate a FastAPI request using its Authorization header."""
        headers = getattr(request, "headers", None)
        authorization = headers.get("authorization") if headers is not None else None
        if not isinstance(authorization, str):
            raise AuthenticationError("Bearer authentication required")
        scheme, separator, token = authorization.partition(" ")
        if (
            not separator
            or scheme.lower() != "bearer"
            or not token
            or token.strip() != token
            or " " in token
            or len(token.encode("utf-8")) > self.max_token_bytes
        ):
            raise AuthenticationError("Bearer authentication required")

        claims = await asyncio.to_thread(self._verify, token)
        subject = claims["sub"]
        if inspect.iscoroutinefunction(self.membership_resolver):
            identity = await self.membership_resolver(self.issuer, subject)
        else:
            membership = await asyncio.to_thread(
                self.membership_resolver, self.issuer, subject
            )
            identity = await membership if inspect.isawaitable(membership) else membership
        if identity is None:
            raise AuthenticationError("Active tenant membership required")
        if (
            not isinstance(identity, MarketplaceIdentity)
            or identity.user_id != subject
            or not isinstance(identity.tenant_id, str)
            or not identity.tenant_id.strip()
            or not isinstance(identity.roles, tuple)
            or any(not isinstance(role, str) or not role.strip() for role in identity.roles)
            or (
                identity.publisher_id is not None
                and (
                    not isinstance(identity.publisher_id, str)
                    or not identity.publisher_id.strip()
                )
            )
        ):
            raise AuthenticationError("Trusted membership resolution failed")
        return identity
