from __future__ import annotations

import hashlib
import io
import zipfile

import pytest

from agentproof.manifest import AgentManifest
from agentproof.registry import SQLiteAgentRegistry


def make_manifest() -> AgentManifest:
    return AgentManifest.from_dict(
        {
            "schema_version": 1,
            "slug": "web-research",
            "name": "Web Research",
            "version": "1.0.0",
            "description": "Read-only web research agent.",
            "publisher_id": "publisher-one",
            "runtime": "python3.12",
            "entrypoint": "agent.main:run",
            "permissions": {
                "actions": ["browser.read"],
                "domains": ["docs.example.com"],
                "data_access": ["public_web"],
            },
        }
    )


def make_package(manifest: AgentManifest, source: bytes = b"agent code") -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("agentproof.yaml", manifest.canonical_json())
        archive.writestr("agent.py", source)
    return output.getvalue()


def test_publish_binds_authenticated_publisher_and_stores_immutable_artifact(
    tmp_path,
) -> None:
    registry = SQLiteAgentRegistry(tmp_path / "registry.sqlite")
    manifest = make_manifest()
    artifact = make_package(manifest)

    published = registry.publish(
        manifest, artifact, authenticated_publisher_id="publisher-one"
    )

    assert published.artifact_digest == hashlib.sha256(artifact).hexdigest()
    assert published.artifact_size == len(artifact)
    assert registry.get("web-research", "1.0.0") == published
    assert registry.download_artifact("web-research", "1.0.0") == artifact


def test_publisher_cannot_spoof_manifest_publisher(tmp_path) -> None:
    registry = SQLiteAgentRegistry(tmp_path / "registry.sqlite")

    with pytest.raises(PermissionError, match="does not match"):
        registry.publish(
            make_manifest(), make_package(make_manifest()), authenticated_publisher_id="attacker"
        )


def test_published_version_cannot_be_overwritten(tmp_path) -> None:
    registry = SQLiteAgentRegistry(tmp_path / "registry.sqlite")
    manifest = make_manifest()
    first = make_package(manifest, b"first")
    registry.publish(manifest, first, authenticated_publisher_id="publisher-one")

    with pytest.raises(ValueError, match="immutable"):
        registry.publish(
            manifest, make_package(manifest, b"second"),
            authenticated_publisher_id="publisher-one"
        )

    assert registry.download_artifact("web-research", "1.0.0") == first


def test_list_versions_can_filter_by_publisher_and_slug(tmp_path) -> None:
    registry = SQLiteAgentRegistry(tmp_path / "registry.sqlite")
    manifest = make_manifest()
    registry.publish(
        manifest, make_package(manifest), authenticated_publisher_id="publisher-one"
    )

    results = registry.list_versions(slug="web-research", publisher_id="publisher-one")

    assert len(results) == 1
    assert results[0].slug == "web-research"
    assert registry.list_versions(publisher_id="other-publisher") == ()


def test_installation_consent_is_bound_to_exact_manifest_digest(tmp_path) -> None:
    registry = SQLiteAgentRegistry(tmp_path / "registry.sqlite")
    manifest = make_manifest()
    published = registry.publish(
        manifest, make_package(manifest), authenticated_publisher_id="publisher-one"
    )

    with pytest.raises(ValueError, match="permissions and retry"):
        registry.grant_installation_consent(
            "tenant-a",
            "web-research",
            "1.0.0",
            authenticated_user_id="user-1",
            expected_manifest_digest="0" * 64,
        )

    consent = registry.grant_installation_consent(
        "tenant-a",
        "web-research",
        "1.0.0",
        authenticated_user_id="user-1",
        expected_manifest_digest=published.manifest_digest,
    )

    assert consent.granted_by == "user-1"
    assert registry.has_installation_consent(
        "tenant-a", "web-research", "1.0.0", published.manifest_digest
    )
    assert not registry.has_installation_consent(
        "tenant-b", "web-research", "1.0.0", published.manifest_digest
    )


def test_consent_requires_existing_version(tmp_path) -> None:
    registry = SQLiteAgentRegistry(tmp_path / "registry.sqlite")

    with pytest.raises(KeyError, match="not found"):
        registry.grant_installation_consent(
            "tenant-a",
            "missing",
            "1.0.0",
            authenticated_user_id="user-1",
            expected_manifest_digest="a" * 64,
        )


def test_registry_rejects_memory_database() -> None:
    with pytest.raises(ValueError, match="file-backed"):
        SQLiteAgentRegistry(":memory:")


def test_registry_rejects_package_with_mismatched_embedded_manifest(tmp_path) -> None:
    registry = SQLiteAgentRegistry(tmp_path / "registry.sqlite")
    manifest = make_manifest()
    different = AgentManifest.from_dict(
        {
            "schema_version": 1,
            "slug": "other-agent",
            "name": "Other",
            "version": "1.0.0",
            "description": "Different package.",
            "publisher_id": "publisher-one",
            "runtime": "python3.12",
            "entrypoint": "agent.main:run",
            "permissions": {"actions": [], "domains": [], "data_access": []},
        }
    )

    with pytest.raises(ValueError, match="does not match"):
        registry.publish(
            manifest, make_package(different), authenticated_publisher_id="publisher-one"
        )
