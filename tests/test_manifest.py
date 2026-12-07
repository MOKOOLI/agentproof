from __future__ import annotations

import pytest

from agentproof.manifest import AgentManifest


def valid_manifest() -> dict[str, object]:
    return {
        "schema_version": 1,
        "slug": "web-research",
        "name": "Web Research",
        "version": "1.2.3",
        "description": "Read-only web research agent.",
        "publisher_id": "trusted-publisher",
        "runtime": "python3.12",
        "entrypoint": "agent.main:run",
        "permissions": {
            "actions": ["browser.read", "browser.navigate"],
            "domains": ["www.example.com", "docs.example.org"],
            "data_access": ["public_web"],
        },
    }


def test_manifest_parses_and_exposes_declared_permissions() -> None:
    manifest = AgentManifest.from_dict(valid_manifest())

    assert manifest.slug == "web-research"
    assert manifest.permissions.actions == ("browser.read", "browser.navigate")
    assert manifest.permissions.domains == ("www.example.com", "docs.example.org")


def test_manifest_digest_is_deterministic() -> None:
    first = AgentManifest.from_dict(valid_manifest())
    second = AgentManifest.from_dict(valid_manifest())

    assert first.canonical_json() == second.canonical_json()
    assert first.content_digest() == second.content_digest()
    assert len(first.content_digest()) == 64


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("slug", "Web Research", "slug"),
        ("version", "1.2", "semantic version"),
        ("publisher_id", "Publisher One", "publisher_id"),
        ("runtime", "shell", "runtime"),
        ("entrypoint", "python -c", "entrypoint"),
    ],
)
def test_invalid_manifest_fields_are_rejected(
    field: str, value: str, message: str
) -> None:
    raw = valid_manifest()
    raw[field] = value

    with pytest.raises(ValueError, match=message):
        AgentManifest.from_dict(raw)


@pytest.mark.parametrize(
    "domain",
    [
        "*.example.com",
        "https://example.com",
        "example.com/path",
        "example.com:443",
        "localhost",
        "Example.com",
    ],
)
def test_non_exact_or_unsafe_domains_are_rejected(domain: str) -> None:
    raw = valid_manifest()
    permissions = raw["permissions"]
    assert isinstance(permissions, dict)
    permissions["domains"] = [domain]

    with pytest.raises(ValueError, match="domain"):
        AgentManifest.from_dict(raw)


def test_duplicate_permissions_are_rejected() -> None:
    raw = valid_manifest()
    permissions = raw["permissions"]
    assert isinstance(permissions, dict)
    permissions["actions"] = ["browser.read", "browser.read"]

    with pytest.raises(ValueError, match="unique"):
        AgentManifest.from_dict(raw)


def test_unknown_manifest_fields_are_rejected() -> None:
    raw = valid_manifest()
    raw["arbitrary_code"] = "run this"

    with pytest.raises(ValueError, match="unknown manifest fields"):
        AgentManifest.from_dict(raw)


def test_boolean_is_not_accepted_as_schema_version() -> None:
    raw = valid_manifest()
    raw["schema_version"] = True

    with pytest.raises(ValueError, match="schema_version"):
        AgentManifest.from_dict(raw)
