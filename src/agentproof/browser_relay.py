"""Authenticated loopback-only HTTP relay for a user-owned LinkedIn browser session.

The relay intentionally exposes read-only page inspection and allowlisted navigation.
It does not expose arbitrary JavaScript, cookies, credentials, or write actions.
"""
from __future__ import annotations

import argparse
import hmac
import secrets
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

from agentproof.browser import DEFAULT_PROFILE, ALLOWED_HOSTS, _validate_url


def _is_loopback_peer(host: str | None) -> bool:
    if host is None:
        return False
    return host in {"127.0.0.1", "::1", "localhost"}


def _safe_linkedin_url(url: str) -> str:
    _validate_url(url)
    parsed = urlparse(url)
    if parsed.hostname not in ALLOWED_HOSTS:
        raise ValueError("LinkedIn host is not allowed")
    return url


def create_app(profile_dir: Path = DEFAULT_PROFILE, token: str | None = None) -> Any:
    """Create the local relay app. FastAPI is an optional dependency."""
    try:
        from fastapi import FastAPI, Header, HTTPException
        from pydantic import BaseModel
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Relay support is not installed. Run: pip install 'agentproof[relay]'"
        ) from exc

    secret = token or secrets.token_urlsafe(32)
    state: dict[str, Any] = {"playwright": None, "context": None, "page": None}

    class NavigateRequest(BaseModel):
        url: str

    @asynccontextmanager
    async def lifespan(app: Any) -> AsyncIterator[None]:
        playwright = await async_playwright().start()
        path = profile_dir.expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(path),
            headless=False,
            viewport={"width": 1440, "height": 960},
            args=["--disable-background-networking", "--disable-component-update"],
        )
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto("https://www.linkedin.com/", wait_until="domcontentloaded", timeout=45000)
        state.update({"playwright": playwright, "context": context, "page": page})
        try:
            yield
        finally:
            await context.close()
            await playwright.stop()

    app = FastAPI(
        title="AgentProof Local Browser Relay",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def local_only(request: Any, call_next: Any) -> Any:
        peer = request.client.host if request.client else None
        from fastapi.responses import JSONResponse

        if not _is_loopback_peer(peer):
            return JSONResponse(status_code=403, content={"detail": "Loopback clients only"})
        host = request.headers.get("host", "").split(":")[0].strip("[]").lower()
        if host not in {"127.0.0.1", "localhost", "::1"}:
            return JSONResponse(status_code=400, content={"detail": "Invalid Host header"})
        origin = request.headers.get("origin")
        if origin:
            parsed_origin = urlparse(origin)
            if parsed_origin.hostname not in {"127.0.0.1", "localhost", "::1"}:
                return JSONResponse(status_code=403, content={"detail": "Cross-origin requests are blocked"})
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return response

    async def require_token(authorization: str | None) -> None:
        supplied = ""
        if authorization and authorization.startswith("Bearer "):
            supplied = authorization[7:]
        if not hmac.compare_digest(supplied, secret):
            raise HTTPException(status_code=401, detail="Missing or invalid local relay token")

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"ok": True, "service": "agentproof-local-relay", "auth_required_for_control": True}

    @app.get("/v1/status")
    async def status(authorization: Annotated[str | None, Header()] = None) -> dict[str, object]:
        await require_token(authorization)
        page = state.get("page")
        if page is None:
            raise HTTPException(status_code=503, detail="Browser is not ready")
        url = page.url
        host = urlparse(url).hostname or ""
        signed_in_hint = host in ALLOWED_HOSTS and any(
            marker in url for marker in ("/feed", "/mynetwork", "/in/")
        )
        return {
            "site": "LinkedIn",
            "url": url,
            "title": await page.title(),
            "session_hint": "likely_signed_in" if signed_in_hint else "not_confirmed",
            "mode": "read_only",
        }

    @app.post("/v1/navigate")
    async def navigate(
        payload: NavigateRequest, authorization: str | None = Header(default=None)
    ) -> dict[str, object]:
        await require_token(authorization)
        try:
            target = _safe_linkedin_url(payload.url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        page = state.get("page")
        if page is None:
            raise HTTPException(status_code=503, detail="Browser is not ready")
        await page.goto(target, wait_until="domcontentloaded", timeout=45000)
        if urlparse(page.url).hostname not in ALLOWED_HOSTS:
            raise HTTPException(status_code=400, detail="Navigation left the LinkedIn host allowlist")
        return {"ok": True, "url": page.url, "title": await page.title()}

    @app.get("/v1/read-page")
    async def read_page(authorization: str | None = Header(default=None)) -> dict[str, object]:
        await require_token(authorization)
        page = state.get("page")
        if page is None:
            raise HTTPException(status_code=503, detail="Browser is not ready")
        if urlparse(page.url).hostname not in ALLOWED_HOSTS:
            raise HTTPException(status_code=403, detail="Page inspection is restricted to LinkedIn")
        # Return visible text only; never expose cookies, local storage, or page scripts.
        text = await page.locator("body").inner_text(timeout=10000)
        return {"url": page.url, "title": await page.title(), "text": text[:12000]}

    app.state.relay_token = secret
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentproof-browser")
    parser.add_argument("--profile-dir", default=str(DEFAULT_PROFILE))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if args.host not in {"127.0.0.1", "::1", "localhost"}:
        print("Refusing non-loopback bind address.", file=sys.stderr)
        return 2
    try:
        import uvicorn
        app = create_app(profile_dir=Path(args.profile_dir))
        token = app.state.relay_token
        print("AgentProof local relay starting.")
        print(f"Base URL: http://{args.host}:{args.port}")
        print(f"One-session bearer token: {token}")
        print("Keep this token private. Complete LinkedIn sign-in in the opened browser.")
        print("Only /v1/status, /v1/navigate and /v1/read-page are available; all are read-only.")
        uvicorn.run(app, host=args.host, port=args.port, access_log=False)
        return 0
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"agentproof-browser relay: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
