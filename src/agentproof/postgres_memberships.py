"""PostgreSQL-backed trusted OIDC subject and tenant membership directory.

Membership lookup happens before tenant context is established, so this
control-plane table is intentionally outside tenant RLS. Grant access only to
the authentication service role; never expose provisioning methods publicly.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from agentproof.marketplace_api import MarketplaceIdentity

_ROLE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_ALLOWED_ROLES = frozenset(
    {"member", "viewer", "publisher", "operator", "tenant_admin", "platform_admin"}
)


class AmbiguousMembershipError(PermissionError):
    """Raised when one OIDC subject has multiple active tenant memberships."""


class PostgresMembershipStore:
    """Resolve OIDC subjects using trusted, deployment-provisioned memberships.

    If a subject belongs to multiple active tenants, callers must configure an
    explicit tenant selector; silently selecting the first membership is unsafe.
    """

    def __init__(self, dsn: str, *, connect_timeout: int = 10) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn must be a non-empty PostgreSQL connection string")
        if isinstance(connect_timeout, bool) or not isinstance(connect_timeout, int) or connect_timeout <= 0:
            raise ValueError("connect_timeout must be a positive integer")
        try:
            import psycopg
        except ImportError as exc:
            raise ImportError(
                "PostgresMembershipStore requires psycopg; install agentproof[postgres]"
            ) from exc
        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self._connect: Any = psycopg.connect

    @staticmethod
    def _validate_text(name: str, value: str, maximum: int) -> None:
        if not isinstance(value, str) or not value.strip() or len(value) > maximum:
            raise ValueError(f"{name} must contain 1 to {maximum} characters")

    @classmethod
    def _validate_issuer(cls, issuer: str) -> None:
        cls._validate_text("issuer", issuer, 2048)
        parsed = urlparse(issuer)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("issuer must be a credential-free HTTPS URL")

    @staticmethod
    def _validate_roles(roles: Sequence[str]) -> tuple[str, ...]:
        if isinstance(roles, (str, bytes)) or not isinstance(roles, Sequence):
            raise ValueError("roles must be a sequence of supported role names")
        normalized = tuple(roles)
        if (
            not normalized
            or len(normalized) > 16
            or any(
                not isinstance(role, str)
                or not _ROLE.fullmatch(role)
                or role not in _ALLOWED_ROLES
                for role in normalized
            )
            or len(set(normalized)) != len(normalized)
        ):
            raise ValueError("roles must be unique supported AgentProof role names")
        return normalized

    def provision_membership(
        self,
        *,
        issuer: str,
        subject: str,
        tenant_id: str,
        roles: Sequence[str],
        publisher_id: str | None = None,
    ) -> None:
        """Create or reactivate a membership; call only from trusted admin code."""
        self._validate_issuer(issuer)
        self._validate_text("subject", subject, 512)
        self._validate_text("tenant_id", tenant_id, 128)
        if publisher_id is not None:
            self._validate_text("publisher_id", publisher_id, 512)
        normalized_roles = self._validate_roles(roles)
        now = datetime.now(UTC)
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """INSERT INTO agentproof_tenant_memberships
                       (issuer, subject, tenant_id, user_id, publisher_id,
                        roles, status, created_at, updated_at, revoked_at)
                       VALUES (%s, %s, %s, %s, %s, %s, 'active', %s, %s, NULL)
                       ON CONFLICT (issuer, subject, tenant_id) DO UPDATE SET
                         user_id = EXCLUDED.user_id,
                         publisher_id = EXCLUDED.publisher_id,
                         roles = EXCLUDED.roles,
                         status = 'active',
                         updated_at = EXCLUDED.updated_at,
                         revoked_at = NULL""",
                    (issuer, subject, tenant_id, subject, publisher_id,
                     list(normalized_roles), now, now),
                )

    def revoke_membership(self, *, issuer: str, subject: str, tenant_id: str) -> bool:
        """Revoke one membership immediately; return whether a row was changed."""
        self._validate_issuer(issuer)
        self._validate_text("subject", subject, 512)
        self._validate_text("tenant_id", tenant_id, 128)
        now = datetime.now(UTC)
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """UPDATE agentproof_tenant_memberships
                       SET status = 'revoked', revoked_at = %s, updated_at = %s
                       WHERE issuer = %s AND subject = %s AND tenant_id = %s
                         AND status = 'active'""",
                    (now, now, issuer, subject, tenant_id),
                )
                return int(cursor.rowcount) == 1

    def resolve_identity(
        self, issuer: str, subject: str, *, tenant_id: str | None = None
    ) -> MarketplaceIdentity | None:
        """Return an active identity; ambiguous cross-tenant subjects fail closed."""
        self._validate_issuer(issuer)
        self._validate_text("subject", subject, 512)
        if tenant_id is not None:
            self._validate_text("tenant_id", tenant_id, 128)
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                if tenant_id is None:
                    cursor.execute(
                        """SELECT user_id, tenant_id, publisher_id, roles
                           FROM agentproof_tenant_memberships
                           WHERE issuer = %s AND subject = %s AND status = 'active'
                           ORDER BY tenant_id LIMIT 2""",
                        (issuer, subject),
                    )
                else:
                    cursor.execute(
                        """SELECT user_id, tenant_id, publisher_id, roles
                           FROM agentproof_tenant_memberships
                           WHERE issuer = %s AND subject = %s AND tenant_id = %s
                             AND status = 'active'""",
                        (issuer, subject, tenant_id),
                    )
                rows = cursor.fetchall()
        if not rows:
            return None
        if len(rows) != 1:
            raise AmbiguousMembershipError(
                "OIDC subject has multiple active tenant memberships; configure a trusted tenant selector"
            )
        user_id, resolved_tenant, publisher_id, roles = rows[0]
        return MarketplaceIdentity(
            user_id=user_id,
            publisher_id=publisher_id,
            tenant_id=resolved_tenant,
            roles=tuple(roles),
        )
