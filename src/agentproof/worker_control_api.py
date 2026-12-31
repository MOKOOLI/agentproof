"""Restricted platform-admin HTTP API for durable worker admission control.

Mount this router only in a separately deployed management service. Its
control-store credential must be distinct from public API and worker roles.
"""
from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Mapping
from typing import Any

from agentproof.api_rate_limits import PostgresBrowserRateLimiter
from agentproof.marketplace_api import IdentityResolver, MarketplaceIdentity

MAX_CONTROL_BODY_BYTES = 2_048
MAX_REASON_CHARS = 500
CONTROL_RATE_LIMIT_BUCKET = "worker.control"


def _state_payload(state: Any) -> dict[str, Any]:
    enabled = getattr(state, "enabled", None)
    epoch = getattr(state, "epoch", None)
    reason = getattr(state, "reason", None)
    updated_by = getattr(state, "updated_by", None)
    updated_at = getattr(state, "updated_at", None)
    isoformat = getattr(updated_at, "isoformat", None)
    if (
        not isinstance(enabled, bool)
        or isinstance(epoch, bool)
        or not isinstance(epoch, int)
        or epoch < 1
        or (reason is not None and not isinstance(reason, str))
        or not isinstance(updated_by, str)
        or not updated_by.strip()
        or not callable(isoformat)
    ):
        raise RuntimeError("worker control store returned an invalid state")
    return {
        "enabled": enabled,
        "epoch": epoch,
        "reason": reason,
        "updated_by": updated_by,
        "updated_at": isoformat(),
    }


async def _read_control_body(request: Any) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        from fastapi import HTTPException

        raise HTTPException(status_code=415, detail="Content-Type must be application/json")
    length = request.headers.get("content-length")
    if length is not None:
        try:
            if int(length) > MAX_CONTROL_BODY_BYTES or int(length) < 0:
                raise ValueError
        except ValueError as exc:
            from fastapi import HTTPException

            raise HTTPException(status_code=413, detail="Control request body is too large") from exc
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_CONTROL_BODY_BYTES:
            from fastapi import HTTPException

            raise HTTPException(status_code=413, detail="Control request body is too large")
        chunks.append(chunk)
    try:
        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate JSON key")
                result[key] = value
            return result

        parsed = json.loads(
            b"".join(chunks).decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=lambda _value: (_ for _ in ()).throw(ValueError("invalid constant")),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        from fastapi import HTTPException

        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(parsed, dict) or set(parsed) != {"enabled", "reason"}:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=422,
            detail="Body must contain exactly 'enabled' and 'reason'",
        )
    enabled = parsed["enabled"]
    reason = parsed["reason"]
    if not isinstance(enabled, bool):
        from fastapi import HTTPException

        raise HTTPException(status_code=422, detail="'enabled' must be a boolean")
    if (
        not isinstance(reason, str)
        or not reason.strip()
        or len(reason) > MAX_REASON_CHARS
        or any(not char.isprintable() and char != "\t" for char in reason)
    ):
        from fastapi import HTTPException

        raise HTTPException(
            status_code=422,
            detail=f"'reason' must contain 1 to {MAX_REASON_CHARS} printable characters",
        )
    return {"enabled": enabled, "reason": reason.strip()}


def create_worker_control_router(
    control_store: Any,
    identity_resolver: IdentityResolver,
    rate_limiter: PostgresBrowserRateLimiter,
    *,
    platform_tenant_id: str,
) -> Any:
    """Create a platform-admin-only router with mandatory shared rate limiting.

    The caller must deploy this router on a private management surface and
    inject a control-store credential authorized to mutate the singleton row.
    It is intentionally not mounted by create_api_platform/create_platform.
    """
    try:
        from fastapi import APIRouter, HTTPException, Request
        from fastapi.responses import JSONResponse
    except ImportError as exc:
        raise RuntimeError(
            "Worker control HTTP support requires FastAPI; install agentproof[marketplace-api]"
        ) from exc

    # FastAPI resolves postponed endpoint annotations against module globals.
    globals()["Request"] = Request
    globals()["JSONResponse"] = JSONResponse

    if not callable(getattr(control_store, "read_state", None)) or not callable(
        getattr(control_store, "set_enabled", None)
    ):
        raise ValueError("control_store must provide read_state and set_enabled")
    if not callable(identity_resolver):
        raise ValueError("identity_resolver must be callable")
    if (
        not isinstance(platform_tenant_id, str)
        or not platform_tenant_id.strip()
        or len(platform_tenant_id) > 256
    ):
        raise ValueError("platform_tenant_id must be a non-empty trusted identifier")
    if type(rate_limiter) is not PostgresBrowserRateLimiter:
        raise ValueError("rate_limiter must be a shared PostgresBrowserRateLimiter")
    limits = getattr(rate_limiter, "limits", None)
    if not isinstance(limits, Mapping) or CONTROL_RATE_LIMIT_BUCKET not in limits:
        raise ValueError("rate_limiter must configure the worker.control bucket")

    router = APIRouter(prefix="/v1/platform/worker-control", tags=["platform-control"])

    async def authorize(request: Request) -> MarketplaceIdentity:
        try:
            resolved = identity_resolver(request)
            identity = await resolved if inspect.isawaitable(resolved) else resolved
        except Exception as exc:
            raise HTTPException(status_code=401, detail="Authentication failed") from exc
        if (
            not isinstance(identity, MarketplaceIdentity)
            or not isinstance(identity.user_id, str)
            or not identity.user_id.strip()
            or len(identity.user_id) > 256
            or not isinstance(identity.tenant_id, str)
            or not identity.tenant_id.strip()
            or len(identity.tenant_id) > 256
            or not isinstance(identity.roles, tuple)
            or any(not isinstance(role, str) or not role.strip() for role in identity.roles)
        ):
            raise HTTPException(status_code=401, detail="Authenticated platform identity required")
        if "platform_admin" not in identity.roles or identity.tenant_id != platform_tenant_id:
            raise HTTPException(
                status_code=403,
                detail="Platform administrator role in the platform tenant required",
            )
        try:
            decision = await asyncio.to_thread(
                rate_limiter.check,
                identity.tenant_id,
                identity.user_id,
                CONTROL_RATE_LIMIT_BUCKET,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail="Platform control rate limiter unavailable"
            ) from exc
        if not getattr(decision, "allowed", False):
            retry_after = getattr(decision, "retry_after_seconds", None)
            if isinstance(retry_after, bool) or not isinstance(retry_after, int) or retry_after < 1:
                retry_after = 60
            raise HTTPException(
                status_code=429,
                detail="Platform control rate limit exceeded",
                headers={"Retry-After": str(retry_after)},
            )
        return identity

    @router.get("")
    async def get_worker_control(request: Request) -> JSONResponse:
        await authorize(request)
        try:
            payload = await asyncio.to_thread(
                lambda: _state_payload(control_store.read_state())
            )
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Worker control state unavailable") from exc
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.post("")
    async def set_worker_control(request: Request) -> JSONResponse:
        identity = await authorize(request)
        body = await _read_control_body(request)
        try:
            state = await asyncio.to_thread(
                control_store.set_enabled,
                body["enabled"],
                actor_id=identity.user_id,
                reason=body["reason"],
            )
            payload = _state_payload(state)
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Worker control update unavailable") from exc
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    return router
