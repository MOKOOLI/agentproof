"""Authenticated tenant-scoped browser run control API prototype."""
from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict
from typing import Any

from agentproof.browser_runs import BrowserRunEvent, BrowserRunStatus, SQLiteBrowserRunStore
from agentproof.browser_approvals import SQLiteBrowserApprovalStore
from agentproof.marketplace_api import MarketplaceIdentity


BrowserIdentityResolver = Callable[
    [Any], MarketplaceIdentity | Awaitable[MarketplaceIdentity]
]


def create_browser_router(
    run_store: Any,
    registry: Any,
    identity_resolver: BrowserIdentityResolver,
    approval_store: Any | None = None,
    resume_store: Any | None = None,
) -> Any:
    """Create an authenticated browser-run API router.

    Run creation requires tenant consent for the exact immutable Marketplace
    manifest digest. Identity and tenant values are never accepted from JSON.
    """
    try:
        from fastapi import APIRouter, HTTPException, Request
        from fastapi.responses import StreamingResponse
    except ImportError as exc:
        raise RuntimeError(
            "Browser API support requires FastAPI. Install agentproof[marketplace-api]."
        ) from exc

    globals()["Request"] = Request
    router = APIRouter(prefix="/v1/browser", tags=["browser-runs"])
    if approval_store is None:
        if not isinstance(run_store, SQLiteBrowserRunStore):
            raise ValueError(
                "A matching approval_store is required for non-SQLite browser run stores"
            )
        approvals = SQLiteBrowserApprovalStore(run_store)
    else:
        approvals = approval_store
    if approvals.run_store is not run_store:
        raise ValueError("approval_store must use the same run_store")

    async def resolve_identity(request: Any) -> tuple[MarketplaceIdentity, str]:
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
        ):
            raise HTTPException(status_code=401, detail="Authenticated identity required")
        tenant_id = identity.tenant_id
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise HTTPException(status_code=403, detail="Tenant membership required")
        return identity, tenant_id

    def event_payload(event: BrowserRunEvent) -> dict[str, Any]:
        return {
            "run_id": event.run_id,
            "sequence": event.sequence,
            "event_type": event.event_type,
            "payload": event.payload,
            "created_at": event.created_at,
        }

    @router.post("/runs", status_code=201)
    async def create_run(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        identity, tenant_id = await resolve_identity(request)
        allowed_fields = {
            "agent_slug",
            "agent_version",
            "max_actions",
            "max_duration_seconds",
            "max_page_chars",
        }
        required_fields = {"agent_slug", "agent_version"}
        if not required_fields.issubset(payload) or set(payload) - allowed_fields:
            raise HTTPException(
                status_code=422,
                detail="Only agent_slug, agent_version, and run budgets are accepted",
            )
        slug = payload["agent_slug"]
        version = payload["agent_version"]
        if not isinstance(slug, str) or not isinstance(version, str):
            raise HTTPException(status_code=422, detail="agent_slug and agent_version must be strings")
        published = registry.get(slug, version)
        if published is None:
            raise HTTPException(status_code=404, detail="Agent version not found")
        if not registry.has_installation_consent(
            tenant_id, slug, version, published.manifest_digest
        ):
            raise HTTPException(
                status_code=403,
                detail="Tenant installation consent for this exact manifest is required",
            )
        budgets = {
            key: payload[key]
            for key in ("max_actions", "max_duration_seconds", "max_page_chars")
            if key in payload
        }
        try:
            run = run_store.create_run(
                tenant_id,
                identity.user_id,
                slug,
                version,
                **budgets,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return asdict(run)

    @router.get("/runs")
    async def list_runs(
        request: Request,
        limit: int = 50,
        before_created_at: str | None = None,
        before_run_id: str | None = None,
    ) -> dict[str, Any]:
        identity, tenant_id = await resolve_identity(request)
        if (before_created_at is None) != (before_run_id is None):
            raise HTTPException(
                status_code=400,
                detail="before_created_at and before_run_id must be supplied together",
            )
        before = (
            (before_created_at, before_run_id)
            if before_created_at is not None and before_run_id is not None
            else None
        )
        creator_scope = (
            None
            if {"tenant_admin", "admin"}.intersection(identity.roles)
            else identity.user_id
        )
        try:
            runs = run_store.list_runs(
                tenant_id,
                created_by=creator_scope,
                limit=limit,
                before=before,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        next_cursor = None
        if len(runs) == limit and runs:
            next_cursor = {
                "before_created_at": runs[-1].created_at,
                "before_run_id": runs[-1].run_id,
            }
        return {
            "items": [asdict(run) for run in runs],
            "count": len(runs),
            "next_cursor": next_cursor,
        }

    @router.get("/runs/{run_id}")
    async def get_run(run_id: str, request: Request) -> dict[str, Any]:
        _, tenant_id = await resolve_identity(request)
        run = run_store.get_run(tenant_id, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Browser run not found")
        return asdict(run)

    @router.get("/runs/{run_id}/events")
    async def list_events(
        run_id: str,
        request: Request,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        _, tenant_id = await resolve_identity(request)
        if run_store.get_run(tenant_id, run_id) is None:
            raise HTTPException(status_code=404, detail="Browser run not found")
        try:
            events = run_store.list_events(
                tenant_id,
                run_id,
                after_sequence=after_sequence,
                limit=limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"items": [event_payload(event) for event in events], "count": len(events)}

    @router.get("/runs/{run_id}/events/stream")
    async def stream_events(
        run_id: str,
        request: Request,
        after_sequence: int = 0,
    ) -> Any:
        """Stream persisted tenant-scoped events with replayable sequence IDs."""
        _, tenant_id = await resolve_identity(request)
        if isinstance(after_sequence, bool) or after_sequence < 0:
            raise HTTPException(status_code=400, detail="after_sequence must be non-negative")
        last_event_id = request.headers.get("last-event-id")
        if last_event_id is not None:
            try:
                header_sequence = int(last_event_id)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail="Last-Event-ID must be an integer"
                ) from exc
            if header_sequence < 0:
                raise HTTPException(
                    status_code=400, detail="Last-Event-ID must be non-negative"
                )
            after_sequence = max(after_sequence, header_sequence)
        if await asyncio.to_thread(run_store.get_run, tenant_id, run_id) is None:
            raise HTTPException(status_code=404, detail="Browser run not found")

        async def generate() -> AsyncIterator[str]:
            cursor = after_sequence
            idle_ticks = 0
            while not await request.is_disconnected():
                events = await asyncio.to_thread(
                    run_store.list_events,
                    tenant_id,
                    run_id,
                    after_sequence=cursor,
                    limit=100,
                )
                for event in events:
                    payload = json.dumps(
                        event_payload(event),
                        separators=(",", ":"),
                        ensure_ascii=False,
                    )
                    yield (
                        f"id: {event.sequence}\n"
                        f"event: {event.event_type}\n"
                        f"data: {payload}\n\n"
                    )
                    cursor = event.sequence

                current = await asyncio.to_thread(
                    run_store.get_run, tenant_id, run_id
                )
                if current is None or (
                    current.status in {
                        BrowserRunStatus.SUCCEEDED,
                        BrowserRunStatus.FAILED,
                        BrowserRunStatus.CANCELLED,
                    }
                    and not events
                ):
                    break
                if events:
                    idle_ticks = 0
                else:
                    idle_ticks += 1
                    if idle_ticks >= 15:
                        yield ": keep-alive\n\n"
                        idle_ticks = 0
                    await asyncio.sleep(1)

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    @router.post("/runs/{run_id}/cancel")
    async def cancel_run(run_id: str, request: Request) -> dict[str, Any]:
        _, tenant_id = await resolve_identity(request)
        try:
            run = run_store.request_cancel(tenant_id, run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Browser run not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return asdict(run)


    @router.post("/runs/{run_id}/approvals", status_code=201)
    async def request_approval(
        run_id: str, request: Request, payload: dict[str, Any]
    ) -> dict[str, Any]:
        identity, tenant_id = await resolve_identity(request)
        allowed = {"step_index", "action", "resource"}
        if set(payload) != allowed:
            raise HTTPException(
                status_code=422,
                detail="Approval request requires only step_index, action, and resource",
            )
        run = run_store.get_run(tenant_id, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Browser run not found")
        if run.created_by != identity.user_id:
            raise HTTPException(status_code=403, detail="Only the run creator may request approval")
        try:
            approval = approvals.request(
                tenant_id, run_id, identity.user_id,
                step_index=payload["step_index"],
                action=payload["action"],
                resource=payload["resource"],
            )
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return asdict(approval)

    @router.get("/runs/{run_id}/approvals")
    async def list_approvals(run_id: str, request: Request) -> dict[str, Any]:
        _, tenant_id = await resolve_identity(request)
        if run_store.get_run(tenant_id, run_id) is None:
            raise HTTPException(status_code=404, detail="Browser run not found")
        items = approvals.list_for_run(tenant_id, run_id)
        return {"items": [asdict(item) for item in items], "count": len(items)}

    @router.post("/approvals/{approval_id}/resume", status_code=202)
    async def resume_approved_run(
        approval_id: str, request: Request, payload: dict[str, Any]
    ) -> dict[str, Any]:
        identity, tenant_id = await resolve_identity(request)
        if not {"tenant_admin", "admin"}.intersection(identity.roles):
            raise HTTPException(
                status_code=403,
                detail="Tenant administrator resume role required",
            )
        if resume_store is None:
            raise HTTPException(
                status_code=503,
                detail="Durable browser resume scheduling is not configured",
            )
        if set(payload) != {"request_digest"}:
            raise HTTPException(
                status_code=422,
                detail="Resume request requires only request_digest",
            )
        try:
            attempt = resume_store.consume_approved(
                tenant_id,
                approval_id,
                identity.user_id,
                expected_request_digest=payload["request_digest"],
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Browser approval not found") from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return asdict(attempt)

    @router.post("/approvals/{approval_id}/decision")
    async def decide_approval(
        approval_id: str, request: Request, payload: dict[str, Any]
    ) -> dict[str, Any]:
        identity, tenant_id = await resolve_identity(request)
        if not {"tenant_admin", "admin"}.intersection(identity.roles):
            raise HTTPException(status_code=403, detail="Tenant administrator approval role required")
        allowed = {"decision", "request_digest", "reason"}
        if not {"decision", "request_digest"}.issubset(payload) or set(payload) - allowed:
            raise HTTPException(
                status_code=422,
                detail="Decision requires decision and request_digest; reason is optional",
            )
        try:
            approval = approvals.decide(
                tenant_id, approval_id, identity.user_id,
                decision=payload["decision"],
                expected_request_digest=payload["request_digest"],
                reason=payload.get("reason"),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Browser approval not found") from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return asdict(approval)

    return router
