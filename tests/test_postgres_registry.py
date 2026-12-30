from __future__ import annotations

import hashlib
import io
import os
import zipfile
from pathlib import Path
from uuid import uuid4

import psycopg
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
