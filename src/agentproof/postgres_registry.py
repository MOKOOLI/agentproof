"""PostgreSQL-backed immutable AgentProof Marketplace registry."""
from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from agentproof.manifest import AgentManifest
from agentproof.package import inspect_agent_package
from agentproof.registry import InstallationConsent, PublishedAgent, _SHA256


class PostgresAgentRegistry:
    """Multi-host registry; tenant consent reads/writes are protected by RLS."""

    def __init__(self, dsn: str, *, connect_timeout: int = 10) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn must be a non-empty PostgreSQL connection string")
        if isinstance(connect_timeout, bool) or not isinstance(connect_timeout, int) or connect_timeout <= 0:
            raise ValueError("connect_timeout must be a positive integer")
        try:
            import psycopg
        except ImportError as exc:
            raise ImportError("PostgresAgentRegistry requires psycopg; install agentproof[postgres]") from exc
        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self._connect: Any = psycopg.connect

    @contextmanager
    def _connection(self, tenant_id: str | None = None) -> Iterator[Any]:
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            if tenant_id is not None:
                if not isinstance(tenant_id, str) or not tenant_id.strip():
                    raise ValueError("tenant_id must be a non-empty string")
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT set_config('agentproof.tenant_id', %s, true)",
                        (tenant_id,),
                    )
            yield connection

    @staticmethod
    def _published(row: tuple[Any, ...]) -> PublishedAgent:
        published_at = row[7]
        return PublishedAgent(
            slug=row[0], version=row[1], publisher_id=row[2],
            manifest_json=row[3], manifest_digest=row[4].strip(),
            artifact_digest=row[5].strip(), artifact_size=int(row[6]),
            published_at=published_at.isoformat(),
        )

    def publish(
        self, manifest: AgentManifest, artifact: bytes, *,
        authenticated_publisher_id: str,
    ) -> PublishedAgent:
        if not isinstance(authenticated_publisher_id, str) or not authenticated_publisher_id.strip():
            raise ValueError("authenticated publisher identity is required")
        if manifest.publisher_id != authenticated_publisher_id:
            raise PermissionError("manifest publisher does not match authenticated publisher")
        if not isinstance(artifact, bytes) or not artifact:
            raise ValueError("artifact must be non-empty bytes")
        inspection = inspect_agent_package(artifact, expected_manifest=manifest)
        manifest = inspection.manifest
        manifest_json = manifest.canonical_json()
        manifest_digest = manifest.content_digest()
        artifact_digest = hashlib.sha256(artifact).hexdigest()
        published_at = datetime.now(UTC)
        try:
            with self._connection() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """INSERT INTO agentproof_marketplace_versions
                        (slug, version, publisher_id, manifest_json, manifest_digest,
                         artifact_digest, artifact, artifact_size, published_at)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (manifest.slug, manifest.version, authenticated_publisher_id,
                         manifest_json, manifest_digest, artifact_digest,
                         artifact, len(artifact), published_at),
                    )
        except Exception as exc:
            # Convert only the expected unique-version conflict. Other database
            # failures must retain their original meaning for operational alerts.
            if getattr(exc, "sqlstate", None) == "23505":
                raise ValueError("this agent version already exists and published versions are immutable") from exc
            raise
        return PublishedAgent(
            manifest.slug, manifest.version, authenticated_publisher_id,
            manifest_json, manifest_digest, artifact_digest, len(artifact),
            published_at.isoformat(),
        )

    def get(self, slug: str, version: str) -> PublishedAgent | None:
        with self._connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT slug,version,publisher_id,manifest_json,manifest_digest,
                    artifact_digest,artifact_size,published_at
                    FROM agentproof_marketplace_versions WHERE slug=%s AND version=%s""",
                    (slug, version),
                )
                row = cursor.fetchone()
        return self._published(row) if row else None

    def list_versions(
        self, *, slug: str | None = None, publisher_id: str | None = None,
        query: str | None = None, limit: int = 50,
    ) -> tuple[PublishedAgent, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be an integer between 1 and 200")
        clauses: list[str] = []
        params: list[Any] = []
        if slug is not None:
            clauses.append("slug = %s")
            params.append(slug)
        if publisher_id is not None:
            clauses.append("publisher_id = %s")
            params.append(publisher_id)
        if query is not None:
            if not isinstance(query, str) or not query.strip() or len(query) > 100:
                raise ValueError("query must contain 1 to 100 non-whitespace characters")
            clauses.append("LOWER(manifest_json) LIKE %s")
            params.append(f"%{query.strip().lower()}%")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(limit)
        with self._connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT slug,version,publisher_id,manifest_json,manifest_digest,
                    artifact_digest,artifact_size,published_at
                    FROM agentproof_marketplace_versions""" + where +
                    " ORDER BY published_at DESC,slug,version LIMIT %s",
                    params,
                )
                rows = cursor.fetchall()
        return tuple(self._published(row) for row in rows)

    def download_artifact(self, slug: str, version: str) -> bytes:
        with self._connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT artifact,artifact_digest FROM agentproof_marketplace_versions
                    WHERE slug=%s AND version=%s""", (slug, version),
                )
                row = cursor.fetchone()
        if row is None:
            raise KeyError("agent version not found")
        artifact = bytes(row[0])
        if hashlib.sha256(artifact).hexdigest() != row[1].strip():
            raise RuntimeError("stored artifact digest mismatch")
        return artifact

    def grant_installation_consent(
        self, tenant_id: str, slug: str, version: str, *,
        authenticated_user_id: str, expected_manifest_digest: str,
    ) -> InstallationConsent:
        for name, value in (("tenant_id", tenant_id), ("authenticated_user_id", authenticated_user_id)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if not isinstance(expected_manifest_digest, str) or not _SHA256.fullmatch(expected_manifest_digest):
            raise ValueError("expected_manifest_digest must be a lowercase SHA-256 digest")
        # Published version rows are immutable by trigger and grants. A row lock
        # is unnecessary; SELECT ... FOR SHARE would require UPDATE privilege
        # and defeat the intended least-privilege API role.
        with self._connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT manifest_digest FROM agentproof_marketplace_versions
                    WHERE slug=%s AND version=%s""", (slug, version),
                )
                row = cursor.fetchone()
                if row is None:
                    raise KeyError("agent version not found")
                if row[0].strip() != expected_manifest_digest:
                    raise ValueError("manifest changed; review permissions and retry consent")
                cursor.execute(
                    """INSERT INTO agentproof_marketplace_installation_consents
                    (tenant_id,slug,version,manifest_digest,granted_by)
                    VALUES (%s,%s,%s,%s,%s)
                    ON CONFLICT (tenant_id,slug,version) DO UPDATE SET
                    manifest_digest=EXCLUDED.manifest_digest,
                    granted_by=EXCLUDED.granted_by,granted_at=NOW()""",
                    (tenant_id, slug, version, expected_manifest_digest, authenticated_user_id),
                )
                cursor.execute(
                    """SELECT tenant_id,slug,version,manifest_digest,granted_by,granted_at
                    FROM agentproof_marketplace_installation_consents
                    WHERE tenant_id=%s AND slug=%s AND version=%s""",
                    (tenant_id, slug, version),
                )
                consent = cursor.fetchone()
        return InstallationConsent(
            tenant_id=consent[0], slug=consent[1], version=consent[2],
            manifest_digest=consent[3].strip(), granted_by=consent[4],
            granted_at=consent[5].isoformat(),
        )

    def has_installation_consent(
        self, tenant_id: str, slug: str, version: str, manifest_digest: str
    ) -> bool:
        with self._connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT 1 FROM agentproof_marketplace_installation_consents
                    WHERE tenant_id=%s AND slug=%s AND version=%s AND manifest_digest=%s""",
                    (tenant_id, slug, version, manifest_digest),
                )
                return cursor.fetchone() is not None

    def list_installations(
        self, tenant_id: str, *, limit: int = 100
    ) -> tuple[InstallationConsent, ...]:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id must be a non-empty string")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be an integer between 1 and 200")
        with self._connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT tenant_id,slug,version,manifest_digest,granted_by,granted_at
                    FROM agentproof_marketplace_installation_consents
                    WHERE tenant_id=%s ORDER BY granted_at DESC,slug,version LIMIT %s""",
                    (tenant_id, limit),
                )
                rows = cursor.fetchall()
        return tuple(InstallationConsent(
            tenant_id=row[0], slug=row[1], version=row[2],
            manifest_digest=row[3].strip(), granted_by=row[4],
            granted_at=row[5].isoformat(),
        ) for row in rows)
