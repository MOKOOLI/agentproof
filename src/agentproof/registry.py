"""SQLite-backed immutable registry for published marketplace agent artifacts.

This module stores package bytes and their validated manifest. It deliberately
does not execute, import, install, or certify uploaded code. The authenticated
publisher ID must come from the platform identity layer, never from an LLM or
the uploaded manifest alone.
"""
from __future__ import annotations

import hashlib
import math
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agentproof.manifest import AgentManifest
from agentproof.package import inspect_agent_package

_SHA256 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class PublishedAgent:
    slug: str
    version: str
    publisher_id: str
    manifest_json: str
    manifest_digest: str
    artifact_digest: str
    artifact_size: int
    published_at: str


@dataclass(frozen=True, slots=True)
class InstallationConsent:
    tenant_id: str
    slug: str
    version: str
    manifest_digest: str
    granted_by: str
    granted_at: str


class SQLiteAgentRegistry:
    """Immutable version registry and explicit tenant installation consent.

    Suitable for local development and a single-host deployment. For a
    multi-host service use a transactional PostgreSQL implementation.
    """

    def __init__(self, database: str | Path, *, timeout_seconds: float = 10.0) -> None:
        self.database = str(database)
        if self.database == ":memory:":
            raise ValueError("SQLiteAgentRegistry requires a file-backed database")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a finite number greater than zero")
        self.timeout_seconds = timeout_seconds
        with closing(self._connect()) as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS agentproof_registry_versions (
                    slug TEXT NOT NULL,
                    version TEXT NOT NULL,
                    publisher_id TEXT NOT NULL,
                    manifest_json TEXT NOT NULL,
                    manifest_digest TEXT NOT NULL,
                    artifact_digest TEXT NOT NULL,
                    artifact BLOB NOT NULL,
                    artifact_size INTEGER NOT NULL CHECK (artifact_size >= 0),
                    published_at TEXT NOT NULL,
                    PRIMARY KEY (slug, version)
                );
                CREATE INDEX IF NOT EXISTS idx_agentproof_registry_publisher
                    ON agentproof_registry_versions(publisher_id, published_at);
                CREATE TABLE IF NOT EXISTS agentproof_installation_consents (
                    tenant_id TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    version TEXT NOT NULL,
                    manifest_digest TEXT NOT NULL,
                    granted_by TEXT NOT NULL,
                    granted_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, slug, version),
                    FOREIGN KEY (slug, version)
                        REFERENCES agentproof_registry_versions(slug, version)
                );
                """
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database,
            timeout=self.timeout_seconds,
            isolation_level=None,
        )
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {int(self.timeout_seconds * 1000)}")
        return connection

    def publish(
        self,
        manifest: AgentManifest,
        artifact: bytes,
        *,
        authenticated_publisher_id: str,
    ) -> PublishedAgent:
        """Publish one immutable artifact version after identity binding."""
        if not authenticated_publisher_id or not authenticated_publisher_id.strip():
            raise ValueError("authenticated publisher identity is required")
        if manifest.publisher_id != authenticated_publisher_id:
            raise PermissionError("manifest publisher does not match authenticated publisher")
        if not isinstance(artifact, bytes) or not artifact:
            raise ValueError("artifact must be non-empty bytes")

        inspection = inspect_agent_package(artifact, expected_manifest=manifest)
        manifest = inspection.manifest
        artifact_digest = hashlib.sha256(artifact).hexdigest()
        manifest_json = manifest.canonical_json()
        manifest_digest = manifest.content_digest()
        published_at = datetime.now(UTC).isoformat()

        try:
            with closing(self._connect()) as connection:
                connection.execute(
                    """
                    INSERT INTO agentproof_registry_versions (
                        slug, version, publisher_id, manifest_json,
                        manifest_digest, artifact_digest, artifact,
                        artifact_size, published_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        manifest.slug,
                        manifest.version,
                        authenticated_publisher_id,
                        manifest_json,
                        manifest_digest,
                        artifact_digest,
                        sqlite3.Binary(artifact),
                        len(artifact),
                        published_at,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError(
                "this agent version already exists and published versions are immutable"
            ) from exc

        return PublishedAgent(
            slug=manifest.slug,
            version=manifest.version,
            publisher_id=authenticated_publisher_id,
            manifest_json=manifest_json,
            manifest_digest=manifest_digest,
            artifact_digest=artifact_digest,
            artifact_size=len(artifact),
            published_at=published_at,
        )

    def get(self, slug: str, version: str) -> PublishedAgent | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT slug, version, publisher_id, manifest_json,
                       manifest_digest, artifact_digest, artifact_size, published_at
                FROM agentproof_registry_versions
                WHERE slug = ? AND version = ?
                """,
                (slug, version),
            ).fetchone()
        return PublishedAgent(*row) if row else None

    def list_versions(
        self,
        *,
        slug: str | None = None,
        publisher_id: str | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> tuple[PublishedAgent, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be an integer between 1 and 200")
        clauses: list[str] = []
        values: list[str | int] = []
        if slug is not None:
            clauses.append("slug = ?")
            values.append(slug)
        if publisher_id is not None:
            clauses.append("publisher_id = ?")
            values.append(publisher_id)
        if query is not None:
            if not isinstance(query, str) or not query.strip() or len(query) > 100:
                raise ValueError("query must contain 1 to 100 non-whitespace characters")
            clauses.append("LOWER(manifest_json) LIKE ?")
            values.append(f"%{query.strip().lower()}%")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = (
            "SELECT slug, version, publisher_id, manifest_json, manifest_digest, "
            "artifact_digest, artifact_size, published_at "
            f"FROM agentproof_registry_versions {where} "
            "ORDER BY published_at DESC, slug, version LIMIT ?"
        )
        values.append(limit)
        with closing(self._connect()) as connection:
            rows = connection.execute(query, values).fetchall()
        return tuple(PublishedAgent(*row) for row in rows)

    def download_artifact(self, slug: str, version: str) -> bytes:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT artifact, artifact_digest
                FROM agentproof_registry_versions
                WHERE slug = ? AND version = ?
                """,
                (slug, version),
            ).fetchone()
        if row is None:
            raise KeyError("agent version not found")
        artifact = bytes(row[0])
        if hashlib.sha256(artifact).hexdigest() != row[1]:
            raise RuntimeError("stored artifact digest mismatch")
        return artifact

    def grant_installation_consent(
        self,
        tenant_id: str,
        slug: str,
        version: str,
        *,
        authenticated_user_id: str,
        expected_manifest_digest: str,
    ) -> InstallationConsent:
        """Record explicit consent for the exact manifest version and digest."""
        for field_name, value in (
            ("tenant_id", tenant_id),
            ("authenticated_user_id", authenticated_user_id),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")
        if not _SHA256.fullmatch(expected_manifest_digest):
            raise ValueError("expected_manifest_digest must be a lowercase SHA-256 digest")

        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT manifest_digest FROM agentproof_registry_versions
                WHERE slug = ? AND version = ?
                """,
                (slug, version),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError("agent version not found")
            if row[0] != expected_manifest_digest:
                connection.rollback()
                raise ValueError("manifest changed; review permissions and retry consent")

            granted_at = datetime.now(UTC).isoformat()
            connection.execute(
                """
                INSERT INTO agentproof_installation_consents (
                    tenant_id, slug, version, manifest_digest, granted_by, granted_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, slug, version) DO UPDATE SET
                    manifest_digest = excluded.manifest_digest,
                    granted_by = excluded.granted_by,
                    granted_at = excluded.granted_at
                """,
                (
                    tenant_id,
                    slug,
                    version,
                    expected_manifest_digest,
                    authenticated_user_id,
                    granted_at,
                ),
            )
            connection.commit()

        return InstallationConsent(
            tenant_id=tenant_id,
            slug=slug,
            version=version,
            manifest_digest=expected_manifest_digest,
            granted_by=authenticated_user_id,
            granted_at=granted_at,
        )

    def has_installation_consent(
        self, tenant_id: str, slug: str, version: str, manifest_digest: str
    ) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT 1 FROM agentproof_installation_consents
                WHERE tenant_id = ? AND slug = ? AND version = ?
                  AND manifest_digest = ?
                """,
                (tenant_id, slug, version, manifest_digest),
            ).fetchone()
        return row is not None

    def list_installations(
        self, tenant_id: str, *, limit: int = 100
    ) -> tuple[InstallationConsent, ...]:
        """List only installation consents belonging to one authenticated tenant."""
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id must be a non-empty string")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be an integer between 1 and 200")
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT tenant_id, slug, version, manifest_digest, granted_by, granted_at
                FROM agentproof_installation_consents
                WHERE tenant_id = ?
                ORDER BY granted_at DESC, slug, version
                LIMIT ?
                """,
                (tenant_id, limit),
            ).fetchall()
        return tuple(InstallationConsent(*row) for row in rows)
