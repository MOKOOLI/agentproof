from __future__ import annotations

import io
import zipfile

import pytest

from agentproof.package import inspect_agent_package


MANIFEST = """schema_version: 1
slug: docs-agent
name: Docs Agent
version: 1.0.0
description: Read public documentation.
publisher_id: publisher-one
runtime: python3.12
entrypoint: agent.main:run
permissions:
  actions: [browser.read]
  domains: [docs.example.com]
  data_access: [public_web]
"""


def make_zip(entries: list[tuple[str, bytes]]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, value in entries:
            archive.writestr(name, value)
    return output.getvalue()


def test_valid_package_is_inspected_without_extraction() -> None:
    result = inspect_agent_package(
        make_zip([("agentproof.yaml", MANIFEST.encode()), ("agent.py", b"def run(): pass")])
    )

    assert result.manifest.slug == "docs-agent"
    assert result.file_count == 2


@pytest.mark.parametrize("name", ["../escape.py", "/absolute.py", "folder\\escape.py", "C:/escape.py"])
def test_unsafe_archive_paths_are_rejected(name: str) -> None:
    with pytest.raises(ValueError, match="unsafe package path"):
        inspect_agent_package(
            make_zip([("agentproof.yaml", MANIFEST.encode()), (name, b"bad")])
        )


def test_package_requires_root_manifest() -> None:
    with pytest.raises(ValueError, match="root-level"):
        inspect_agent_package(make_zip([("nested/agentproof.yaml", MANIFEST.encode())]))


def test_invalid_zip_is_rejected() -> None:
    with pytest.raises(ValueError, match="valid ZIP"):
        inspect_agent_package(b"not a zip")


def test_package_rejects_duplicate_members() -> None:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("agentproof.yaml", MANIFEST)
        archive.writestr("agentproof.yaml", MANIFEST)

    with pytest.raises(ValueError, match="duplicate package path"):
        inspect_agent_package(output.getvalue())


def test_package_manifest_is_parsed_with_safe_yaml() -> None:
    unsafe = MANIFEST + "extra: !!python/object/apply:os.system ['echo unsafe']\n"

    with pytest.raises(ValueError, match="manifest is not valid safe YAML|unknown manifest fields"):
        inspect_agent_package(make_zip([("agentproof.yaml", unsafe.encode())]))
