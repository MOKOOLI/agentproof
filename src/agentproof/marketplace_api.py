"""Authenticated HTTP API for the AgentProof Marketplace prototype.

The API deliberately accepts an injected identity resolver. It has no insecure
"default user" mode and never trusts publisher or tenant identity from payloads.
"""
from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any

import yaml


@dataclass(frozen=True, slots=True)
class MarketplaceIdentity:
    """Identity established by a trusted authentication integration."""

    user_id: str
    publisher_id: str | None = None
    tenant_id: str | None = None
    roles: tuple[str, ...] = ()


IdentityResolver = Callable[[Any], MarketplaceIdentity | Awaitable[MarketplaceIdentity]]
MAX_MANIFEST_BYTES = 16_384
MAX_ARTIFACT_BYTES = 50 * 1024 * 1024


async def _read_limited_body(request: Any, maximum_bytes: int) -> bytes:
    """Read an upload incrementally and stop before buffering beyond its limit."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > maximum_bytes:
            from fastapi import HTTPException

            raise HTTPException(status_code=413, detail="Artifact exceeds upload limit")
        chunks.append(chunk)
    return b"".join(chunks)


def create_marketplace_router(registry: Any, identity_resolver: IdentityResolver) -> Any:
    """Build a FastAPI router backed by a registry and trusted identity resolver.

    The caller must mount this router behind TLS and supply an authentication
    resolver that verifies signatures/session state and tenant membership.
    """
    try:
        from fastapi import APIRouter, Header, HTTPException, Request
        from fastapi.responses import Response
    except ImportError as exc:
        raise RuntimeError(
            "Marketplace API support requires FastAPI. Install agentproof[marketplace-api]."
        ) from exc

    # FastAPI resolves postponed annotations against the endpoint module globals.
    globals()["Request"] = Request

    from agentproof.manifest import AgentManifest

    router = APIRouter(prefix="/v1/marketplace", tags=["marketplace"])

    async def identity_for(request: Any) -> MarketplaceIdentity:
        try:
            resolved = identity_resolver(request)
            identity = await resolved if inspect.isawaitable(resolved) else resolved
        except Exception as exc:
            raise HTTPException(status_code=401, detail="Authentication failed") from exc
        if (
            not isinstance(identity, MarketplaceIdentity)
            or not isinstance(identity.user_id, str)
            or not identity.user_id.strip()
            or not isinstance(identity.roles, tuple)
            or any(not isinstance(role, str) or not role.strip() for role in identity.roles)
            or (
                identity.publisher_id is not None
                and (
                    not isinstance(identity.publisher_id, str)
                    or not identity.publisher_id.strip()
                )
            )
            or (
                identity.tenant_id is not None
                and (
                    not isinstance(identity.tenant_id, str)
                    or not identity.tenant_id.strip()
                )
            )
        ):
            raise HTTPException(status_code=401, detail="Authenticated identity required")
        return identity

    def published_payload(item: Any) -> dict[str, Any]:
        payload = asdict(item)
        payload.pop("artifact", None)
        return payload

    @router.post("/agents", status_code=201)
    async def publish_agent(
        request: Request,
        x_agentproof_manifest: str = Header(default="", alias="X-AgentProof-Manifest"),
    ) -> dict[str, Any]:
        identity = await identity_for(request)
        if "publisher" not in identity.roles or not identity.publisher_id:
            raise HTTPException(status_code=403, detail="Publisher role required")
        if not x_agentproof_manifest or len(x_agentproof_manifest.encode("utf-8")) > MAX_MANIFEST_BYTES:
            raise HTTPException(status_code=400, detail="Missing or oversized manifest header")
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/zip":
            raise HTTPException(status_code=415, detail="Content-Type must be application/zip")
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_ARTIFACT_BYTES:
                    raise HTTPException(status_code=413, detail="Artifact exceeds upload limit")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid Content-Length") from exc
        artifact = await _read_limited_body(request, MAX_ARTIFACT_BYTES)
        if not artifact:
            raise HTTPException(status_code=400, detail="Artifact upload is empty")
        try:
            raw = yaml.safe_load(x_agentproof_manifest)
            manifest = AgentManifest.from_dict(raw)
            item = registry.publish(
                manifest,
                artifact,
                authenticated_publisher_id=identity.publisher_id,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ValueError, yaml.YAMLError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return published_payload(item)

    @router.get("/agents")
    async def list_agents(
        request: Request,
        limit: int = 50,
        query: str | None = None,
        publisher_id: str | None = None,
    ) -> dict[str, Any]:
        await identity_for(request)
        if not 1 <= limit <= 100:
            raise HTTPException(status_code=400, detail="limit must be between 1 and 100")
        if query is not None and (not query.strip() or len(query) > 100):
            raise HTTPException(status_code=400, detail="query must contain 1 to 100 characters")
        if publisher_id is not None and (not publisher_id.strip() or len(publisher_id) > 64):
            raise HTTPException(status_code=400, detail="invalid publisher_id filter")
        items = registry.list_versions(
            limit=limit, query=query, publisher_id=publisher_id
        )
        return {"items": [published_payload(item) for item in items], "count": len(items)}

    @router.get("/agents/{slug}/versions/{version}")
    async def get_agent(slug: str, version: str, request: Request) -> dict[str, Any]:
        await identity_for(request)
        item = registry.get(slug, version)
        if item is None:
            raise HTTPException(status_code=404, detail="Agent version not found")
        return published_payload(item)

    @router.get("/agents/{slug}/versions/{version}/artifact")
    async def download_agent(slug: str, version: str, request: Request) -> Any:
        identity = await identity_for(request)
        item = registry.get(slug, version)
        if item is None:
            raise HTTPException(status_code=404, detail="Agent version not found")
        is_publisher = (
            "publisher" in identity.roles
            and identity.publisher_id == item.publisher_id
        )
        has_consent = bool(
            identity.tenant_id
            and registry.has_installation_consent(
                identity.tenant_id, slug, version, item.manifest_digest
            )
        )
        if not (is_publisher or has_consent):
            raise HTTPException(
                status_code=403,
                detail="Publisher ownership or tenant installation consent is required",
            )
        try:
            artifact = registry.download_artifact(slug, version)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Agent version not found") from exc
        return Response(
            content=artifact,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{slug}-{version}.zip"',
                "X-AgentProof-SHA256": item.artifact_digest,
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post("/agents/{slug}/versions/{version}/consent")
    async def grant_consent(
        slug: str,
        version: str,
        request: Request,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        identity = await identity_for(request)
        if not identity.tenant_id:
            raise HTTPException(status_code=403, detail="Tenant membership required")
        if set(payload) != {"manifest_digest"} or not isinstance(payload["manifest_digest"], str):
            raise HTTPException(status_code=422, detail="Only manifest_digest is accepted")
        try:
            consent = registry.grant_installation_consent(
                identity.tenant_id,
                slug,
                version,
                authenticated_user_id=identity.user_id,
                expected_manifest_digest=payload["manifest_digest"],
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Agent version not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return asdict(consent)

    @router.get("/installations")
    async def list_installations(request: Request, limit: int = 100) -> dict[str, Any]:
        identity = await identity_for(request)
        if not identity.tenant_id:
            raise HTTPException(status_code=403, detail="Tenant membership required")
        if not 1 <= limit <= 200:
            raise HTTPException(status_code=400, detail="limit must be between 1 and 200")
        items = registry.list_installations(identity.tenant_id, limit=limit)
        return {"items": [asdict(item) for item in items], "count": len(items)}

    return router
