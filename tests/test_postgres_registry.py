from __future__ import annotations

import hashlib
import io
import os
import zipfile
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest
from psycopg.conninfo import make_conninfo

from agentproof.manifest import AgentManifest
from agentproof.postgres_registry import PostgresAgentRegistry

DSN = os.getenv("AGENTPROOF_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="PostgreSQL integration DSN not configured")
MIGRATION = Path(__file__).parents[1] / "migrations" / "0002_marketplace_registry.sql"


def make_manifest() -> AgentManifest:
    return AgentManifest.from_dict({
        "schema_version": 1, "slug": "pg-registry-test", "name": "Postgres Registry Test",
        "version": "1.0.0", "description": "Integration test agent",
        "publisher_id": "publisher-test", "runtime": "python3.12",
        "entrypoint": "agent.main:run",
        "permissions": {"actions": ["browser.read"], "domains": ["docs.example.com"],
                        "data_access": ["public_web"]},
    })


def make_package(manifest: AgentManifest) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("agentproof.yaml", manifest.canonical_json())
        archive.writestr("agent.py", b"def run(): return None")
    return stream.getvalue()


def test_postgres_marketplace_registry_migration_and_tenant_consent() -> None:
    assert DSN is not None
    schema = f"agentproof_marketplace_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        migration_sql = MIGRATION.read_text(encoding="utf-8")
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(migration_sql)
                cursor.execute(migration_sql)

        registry = PostgresAgentRegistry(scoped_dsn)
        manifest = make_manifest()
        artifact = make_package(manifest)
        published = registry.publish(
            manifest, artifact, authenticated_publisher_id="publisher-test"
        )
        assert published.artifact_digest == hashlib.sha256(artifact).hexdigest()
        assert registry.get(manifest.slug, manifest.version) == published
        assert registry.download_artifact(manifest.slug, manifest.version) == artifact
        assert registry.list_versions(publisher_id="publisher-test") == (published,)

        with pytest.raises(ValueError, match="immutable"):
            registry.publish(
                manifest, make_package(manifest), authenticated_publisher_id="publisher-test"
            )

        with pytest.raises(ValueError, match="review permissions"):
            registry.grant_installation_consent(
                "tenant-a", manifest.slug, manifest.version,
                authenticated_user_id="user-a", expected_manifest_digest="0" * 64,
            )

        consent = registry.grant_installation_consent(
            "tenant-a", manifest.slug, manifest.version,
            authenticated_user_id="user-a",
            expected_manifest_digest=published.manifest_digest,
        )
        assert consent.granted_by == "user-a"
        assert registry.has_installation_consent(
            "tenant-a", manifest.slug, manifest.version, published.manifest_digest
        )
        assert not registry.has_installation_consent(
            "tenant-b", manifest.slug, manifest.version, published.manifest_digest
        )
        assert len(registry.list_installations("tenant-a")) == 1
        assert registry.list_installations("tenant-b") == ()

        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                with pytest.raises(psycopg.Error, match="immutable"):
                    cursor.execute(
                        "UPDATE agentproof_marketplace_versions SET publisher_id='attacker' "
                        "WHERE slug=%s AND version=%s",
                        (manifest.slug, manifest.version),
                    )
                connection.rollback()
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_postgres_marketplace_rls_is_enforced_for_non_owner_role() -> None:
    """Exercise the consent policy as a role that cannot bypass PostgreSQL RLS."""
    assert DSN is not None
    schema = f"agentproof_marketplace_rls_{uuid4().hex[:10]}"
    role = f"agentproof_rls_{uuid4().hex[:10]}"
    role_ident = sql.Identifier(role)
    schema_ident = sql.Identifier(schema)

    with psycopg.connect(DSN, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(schema_ident))
            cursor.execute(
                sql.SQL("CREATE ROLE {} NOLOGIN NOSUPERUSER NOBYPASSRLS").format(
                    role_ident
                )
            )
            cursor.execute(
                sql.SQL("GRANT {} TO {}").format(
                    role_ident, sql.Identifier(connection.info.user)
                )
            )

    scoped_dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")
    try:
        migration_sql = MIGRATION.read_text(encoding="utf-8")
        with psycopg.connect(scoped_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute(migration_sql)
                cursor.execute(
                    sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                        schema_ident, role_ident
                    )
                )
                cursor.execute(
                    sql.SQL(
                        "GRANT SELECT, INSERT ON agentproof_marketplace_versions TO {}"
                    ).format(role_ident)
                )
                cursor.execute(
                    sql.SQL(
                        "GRANT SELECT, INSERT, UPDATE "
                        "ON agentproof_marketplace_installation_consents TO {}"
                    ).format(role_ident)
                )

        registry = PostgresAgentRegistry(scoped_dsn)
        original_connect = registry._connect

        def connect_as_restricted_role(*args, **kwargs):
            connection = original_connect(*args, **kwargs)
            with connection.cursor() as cursor:
                cursor.execute(sql.SQL("SET ROLE {}").format(role_ident))
            return connection

        registry._connect = connect_as_restricted_role
        manifest = make_manifest()
        artifact = make_package(manifest)
        published = registry.publish(
            manifest, artifact, authenticated_publisher_id="publisher-test"
        )
        consent = registry.grant_installation_consent(
            "tenant-a",
            manifest.slug,
            manifest.version,
            authenticated_user_id="user-a",
            expected_manifest_digest=published.manifest_digest,
        )
        assert consent.tenant_id == "tenant-a"
        assert registry.has_installation_consent(
            "tenant-a", manifest.slug, manifest.version, published.manifest_digest
        )
        assert not registry.has_installation_consent(
            "tenant-b", manifest.slug, manifest.version, published.manifest_digest
        )

        # No tenant context must expose no tenant-owned consent rows.
        with registry._connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM agentproof_marketplace_installation_consents"
                )
                assert cursor.fetchone()[0] == 0

        # A tenant cannot create a row for a different tenant even when it knows
        # the target tenant ID and the exact public artifact digest.
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with registry._connection("tenant-b") as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """INSERT INTO agentproof_marketplace_installation_consents
                        (tenant_id,slug,version,manifest_digest,granted_by)
                        VALUES (%s,%s,%s,%s,%s)""",
                        (
                            "tenant-a",
                            manifest.slug,
                            manifest.version,
                            published.manifest_digest,
                            "attacker",
                        ),
                    )
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    sql.SQL("DROP SCHEMA {} CASCADE").format(schema_ident)
                )
                cursor.execute(sql.SQL("DROP OWNED BY {}").format(role_ident))
                cursor.execute(sql.SQL("DROP ROLE {}").format(role_ident))
