"""Safe structural inspection of marketplace ZIP artifacts.

No archive member is extracted to the filesystem and no package code is run.
"""
from __future__ import annotations

import io
import stat
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath

import yaml

from agentproof.manifest import AgentManifest

MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_FILES = 500
MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_MEMBER_BYTES = 25 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100


@dataclass(frozen=True, slots=True)
class PackageInspection:
    manifest: AgentManifest
    file_count: int
    uncompressed_size: int


def inspect_agent_package(
    archive_bytes: bytes,
    *,
    expected_manifest: AgentManifest | None = None,
) -> PackageInspection:
    """Validate ZIP layout, limits, and embedded agentproof.yaml manifest."""
    if not isinstance(archive_bytes, bytes) or not archive_bytes:
        raise ValueError("package must be non-empty bytes")
    if len(archive_bytes) > MAX_ARCHIVE_BYTES:
        raise ValueError("package exceeds maximum compressed size")

    try:
        archive = zipfile.ZipFile(io.BytesIO(archive_bytes))
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError("package must be a valid ZIP archive") from exc

    with archive:
        infos = archive.infolist()
        if not infos or len(infos) > MAX_FILES:
            raise ValueError("package must contain between 1 and 500 files")

        seen: set[str] = set()
        total_size = 0
        manifest_info: zipfile.ZipInfo | None = None

        for info in infos:
            name = info.filename
            path = PurePosixPath(name)
            if (
                not name
                or "\\" in name
                or name.startswith("/")
                or "//" in name
                or "/./" in name
                or "/../" in name
                or path.is_absolute()
                or any(part in {"", ".", ".."} for part in path.parts)
                or (len(path.parts) > 0 and ":" in path.parts[0])
            ):
                raise ValueError(f"unsafe package path: {name!r}")
            if name in seen:
                raise ValueError(f"duplicate package path: {name}")
            seen.add(name)

            unix_mode = info.external_attr >> 16
            if stat.S_ISLNK(unix_mode):
                raise ValueError(f"symbolic links are not allowed: {name}")
            if info.flag_bits & 0x1:
                raise ValueError(f"encrypted archive members are not allowed: {name}")
            if info.file_size > MAX_MEMBER_BYTES:
                raise ValueError(f"package member exceeds size limit: {name}")
            total_size += info.file_size
            if total_size > MAX_UNCOMPRESSED_BYTES:
                raise ValueError("package exceeds maximum uncompressed size")
            if info.file_size and info.compress_size == 0:
                raise ValueError(f"invalid compression metadata: {name}")
            if info.compress_size and info.file_size / info.compress_size > MAX_COMPRESSION_RATIO:
                raise ValueError(f"package member compression ratio exceeds limit: {name}")
            if name == "agentproof.yaml":
                manifest_info = info

        if manifest_info is None:
            raise ValueError("package must contain root-level agentproof.yaml")

        try:
            manifest_raw = yaml.safe_load(archive.read(manifest_info))
        except (yaml.YAMLError, OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:
            raise ValueError("package manifest is not valid safe YAML") from exc
        if not isinstance(manifest_raw, dict):
            raise ValueError("package manifest must be a YAML object")

        manifest = AgentManifest.from_dict(manifest_raw)
        if expected_manifest is not None and (
            manifest.canonical_json() != expected_manifest.canonical_json()
        ):
            raise ValueError("embedded manifest does not match the submitted manifest")

        return PackageInspection(
            manifest=manifest,
            file_count=len(infos),
            uncompressed_size=total_size,
        )
