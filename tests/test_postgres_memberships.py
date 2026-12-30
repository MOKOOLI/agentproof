from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from agentproof.postgres_memberships import (
    AmbiguousMembershipError,
    PostgresMembershipStore,
)

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
MIGRATION = Path(__file__).parents[1] / "migrations" / "0013_tenant_memberships.sql"


def test_postgres_membership_lifecycle_and_ambiguous_tenant_resolution() -> None:
    if DSN is None:
        pytest.skip("PostgreSQL integration DSN not configured")
    schema = f"agentproof_membership_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        migration = MIGRATION.read_text(encoding="utf-8")
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(migration)
                cursor.execute(migration)

        store = PostgresMembershipStore(scoped_dsn)
        issuer = "https://identity.example.test/"
        store.provision_membership(
            issuer=issuer, subject="user-a", tenant_id="tenant-a",
            roles=("member", "publisher"), publisher_id="publisher-a",
        )
        identity = store.resolve_identity(issuer, "user-a")
        assert identity is not None
        assert identity.user_id == "user-a"
        assert identity.tenant_id == "tenant-a"
        assert identity.publisher_id == "publisher-a"
        assert identity.roles == ("member", "publisher")

        store.provision_membership(
            issuer=issuer, subject="user-a", tenant_id="tenant-b",
            roles=("viewer",),
        )
        with pytest.raises(AmbiguousMembershipError):
            store.resolve_identity(issuer, "user-a")
        tenant_b = store.resolve_identity(issuer, "user-a", tenant_id="tenant-b")
        assert tenant_b is not None and tenant_b.tenant_id == "tenant-b"

        assert store.revoke_membership(
            issuer=issuer, subject="user-a", tenant_id="tenant-b"
        )
        assert not store.revoke_membership(
            issuer=issuer, subject="user-a", tenant_id="tenant-b"
        )
        tenant_a = store.resolve_identity(issuer, "user-a")
        assert tenant_a is not None and tenant_a.tenant_id == "tenant-a"

        # Re-provisioning is an explicit reactivation and updates roles.
        store.provision_membership(
            issuer=issuer, subject="user-a", tenant_id="tenant-b",
            roles=("viewer", "member"),
        )
        reactivated = store.resolve_identity(
            issuer, "user-a", tenant_id="tenant-b"
        )
        assert reactivated is not None
        assert reactivated.roles == ("viewer", "member")
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.mark.parametrize(
    "roles",
    [(), ("publisher", "publisher"), ("root",), ("bad role",), "publisher", ("member", [])],
)
def test_membership_store_rejects_unsafe_role_assignments(roles) -> None:
    with pytest.raises(ValueError):
        PostgresMembershipStore._validate_roles(roles)


@pytest.mark.parametrize(
    "issuer",
    ["http://identity.example.test", "https:///missing-host", "https://user:pass@example.test"],
)
def test_membership_store_rejects_untrusted_issuer_without_database_access(issuer) -> None:
    with pytest.raises(ValueError, match="HTTPS URL"):
        PostgresMembershipStore._validate_issuer(issuer)
