"""Marketplace agent manifest parsing and deterministic content identity.

Manifests are untrusted publisher input. Validation is structural only; it is
not a security certification and must be followed by sandboxed evaluation.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_VERSION = re.compile(
    r"^(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*))?"
    r"(?:\\+([0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*))?$"
)
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_ENTRYPOINT = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True, slots=True)
class AgentPermissions:
    """Explicit capability declaration requested by an agent package."""

    actions: tuple[str, ...]
    domains: tuple[str, ...]
    data_access: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AgentManifest:
    """Validated, immutable representation of a marketplace agent manifest."""

    schema_version: int
    slug: str
    name: str
    version: str
    description: str
    publisher_id: str
    runtime: str
    entrypoint: str
    permissions: AgentPermissions

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AgentManifest:
        if not isinstance(raw, dict):
            raise ValueError("manifest must be an object")

        required = (
            "schema_version", "slug", "name", "version", "description",
            "publisher_id", "runtime", "entrypoint", "permissions",
        )
        missing = [key for key in required if key not in raw]
        if missing:
            raise ValueError(f"missing required manifest fields: {', '.join(missing)}")

        if set(raw) - set(required):
            extra = sorted(set(raw) - set(required))
            raise ValueError(f"unknown manifest fields: {', '.join(extra)}")

        if raw["schema_version"] != 1 or isinstance(raw["schema_version"], bool):
            raise ValueError("schema_version must be integer 1")

        slug = _string(raw["slug"], "slug")
        if not _SLUG.fullmatch(slug):
            raise ValueError("slug must be a lowercase URL-safe identifier")

        name = _string(raw["name"], "name")
        if len(name) > 100:
            raise ValueError("name must be at most 100 characters")

        description = _string(raw["description"], "description")
        if len(description) > 2000:
            raise ValueError("description must be at most 2000 characters")

        version = _string(raw["version"], "version")
        if not _VERSION.fullmatch(version):
            raise ValueError("version must be a valid semantic version")

        publisher_id = _string(raw["publisher_id"], "publisher_id")
        if not _IDENTIFIER.fullmatch(publisher_id):
            raise ValueError("publisher_id must be a lowercase identifier")

        runtime = _string(raw["runtime"], "runtime")
        if runtime not in {"python3.11", "python3.12", "python3.13", "wasm"}:
            raise ValueError("unsupported runtime")

        entrypoint = _string(raw["entrypoint"], "entrypoint")
        if not _ENTRYPOINT.fullmatch(entrypoint):
            raise ValueError("entrypoint must use module:callable syntax")

        permissions_raw = raw["permissions"]
        if not isinstance(permissions_raw, dict):
            raise ValueError("permissions must be an object")
        expected_permission_keys = {"actions", "domains", "data_access"}
        if set(permissions_raw) != expected_permission_keys:
            raise ValueError("permissions must contain exactly actions, domains, and data_access")

        actions = _string_list(permissions_raw["actions"], "permissions.actions")
        domains = _string_list(permissions_raw["domains"], "permissions.domains")
        data_access = _string_list(permissions_raw["data_access"], "permissions.data_access")

        if len(actions) != len(set(actions)) or len(domains) != len(set(domains)):
            raise ValueError("permission entries must be unique")
        if len(data_access) != len(set(data_access)):
            raise ValueError("permission entries must be unique")

        for action in actions:
            if not _IDENTIFIER.fullmatch(action):
                raise ValueError(f"invalid action permission: {action}")
        for scope in data_access:
            if not _IDENTIFIER.fullmatch(scope):
                raise ValueError(f"invalid data access permission: {scope}")
        for domain in domains:
            _validate_domain(domain)

        return cls(
            schema_version=1,
            slug=slug,
            name=name,
            version=version,
            description=description,
            publisher_id=publisher_id,
            runtime=runtime,
            entrypoint=entrypoint,
            permissions=AgentPermissions(
                actions=actions,
                domains=domains,
                data_access=data_access,
            ),
        )

    def canonical_json(self) -> str:
        """Return stable JSON for signatures, storage, and reproducible hashing."""
        payload = {
            "schema_version": self.schema_version,
            "slug": self.slug,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "publisher_id": self.publisher_id,
            "runtime": self.runtime,
            "entrypoint": self.entrypoint,
            "permissions": {
                "actions": list(self.permissions.actions),
                "domains": list(self.permissions.domains),
                "data_access": list(self.permissions.data_access),
            },
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def content_digest(self) -> str:
        """SHA-256 digest of the canonical manifest (not the whole package)."""
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


def _string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    if value != value.strip():
        raise ValueError(f"{field} must not contain surrounding whitespace")
    return value


def _string_list(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    if any(not isinstance(item, str) or not item or item != item.strip() for item in value):
        raise ValueError(f"{field} entries must be non-empty strings without surrounding whitespace")
    return tuple(value)


def _validate_domain(domain: str) -> None:
    if domain != domain.lower() or len(domain) > 253:
        raise ValueError(f"invalid exact domain: {domain}")
    if any(char in domain for char in "/:*@?#") or domain.startswith(".") or domain.endswith("."):
        raise ValueError(f"domain must be an exact hostname without URL components: {domain}")
    labels = domain.split(".")
    if len(labels) < 2 or any(
        not label or len(label) > 63 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
        for label in labels
    ):
        raise ValueError(f"invalid exact domain: {domain}")
