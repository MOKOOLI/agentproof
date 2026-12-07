"""Local, user-visible browser bootstrap for AgentProof's first LinkedIn proof of concept.

The browser runs on the user's own machine. Credentials are entered only into the
real website by the user; AgentProof never accepts or stores passwords.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import statistics
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_PROFILE = Path.home() / ".agentproof" / "browser-profiles" / "linkedin"
ALLOWED_HOSTS = {"linkedin.com", "www.linkedin.com"}


def _validate_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        raise ValueError("Only https://www.linkedin.com/ is allowed in this proof of concept.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing credentials are not allowed.")
    return url


async def open_linkedin(profile_dir: Path = DEFAULT_PROFILE) -> dict[str, object]:
    """Open a persistent local browser; the human completes sign-in interactively."""
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Browser support is not installed. Run: pip install 'agentproof[browser]'"
        ) from exc

    profile_dir = profile_dir.expanduser().resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(profile_dir, 0o700)
    except OSError:
        pass

    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=False,
            viewport={"width": 1440, "height": 960},
            args=["--disable-background-networking", "--disable-component-update"],
        )
        page = context.pages[0] if context.pages else await context.new_page()
        started = time.perf_counter()
        await page.goto("https://www.linkedin.com/", wait_until="domcontentloaded", timeout=45000)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        print("\nLinkedIn is open in your local browser.")
        print("Sign in directly on LinkedIn if needed. Do not send your password or OTP to AgentProof.")
        print("This local browser profile stores your LinkedIn session on this computer.")
        input("After you finish signing in, press Enter here to check the session: ")

        current_url = page.url
        host = urlparse(current_url).hostname or ""
        signed_in = host.endswith("linkedin.com") and (
            "/feed" in current_url or "/mynetwork" in current_url or "/in/" in current_url
        )
        result = {
            "site": "LinkedIn",
            "navigation_ms": elapsed_ms,
            "url": current_url,
            "title": await page.title(),
            "session_check": "likely_signed_in" if signed_in else "not_confirmed",
            "profile_directory": str(profile_dir),
            "credentials_collected_by_agentproof": False,
        }
        print(json.dumps(result, indent=2))
        print("Close the browser window when you are finished.")
        await page.wait_for_event("close", timeout=0)
        return result


async def benchmark(url: str, samples: int = 5) -> dict[str, object]:
    """Measure repeated local navigation timings; not a vendor comparison."""
    url = _validate_url(url)
    if not 1 <= samples <= 20:
        raise ValueError("samples must be between 1 and 20")
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError("Install browser support with: pip install 'agentproof[browser]'") from exc
    async with async_playwright() as playwright:
        startup_started = time.perf_counter()
        browser = await playwright.chromium.launch(headless=True)
        startup_ms = round((time.perf_counter() - startup_started) * 1000, 1)
        try:
            page = await browser.new_page()
            timings: list[float] = []
            status: int | None = None
            for _ in range(samples):
                started = time.perf_counter()
                response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                timings.append((time.perf_counter() - started) * 1000)
                status = response.status if response else status
            ordered = sorted(timings)
            p95_index = max(0, math.ceil(len(ordered) * 0.95) - 1)
            return {
                "url": url,
                "browser_startup_ms": startup_ms,
                "first_navigation_ms": round(timings[0], 1),
                "median_navigation_ms": round(statistics.median(timings), 1),
                "p95_navigation_ms": round(ordered[p95_index], 1),
                "samples": len(timings),
                "http_status": status,
                "title": await page.title(),
                "measurement": "local Chromium navigation to DOMContentLoaded; repeated on one browser session",
                "not_a_vendor_comparison": True,
            }
        finally:
            await browser.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentproof-browser")
    commands = parser.add_subparsers(dest="command", required=True)
    linkedin = commands.add_parser("linkedin", help="open a local LinkedIn session for manual sign-in")
    linkedin.add_argument("--profile-dir", type=Path, default=DEFAULT_PROFILE)
    bench = commands.add_parser("benchmark", help="measure local navigation timing")
    bench.add_argument("--url", default="https://www.linkedin.com/")
    bench.add_argument("--samples", type=int, default=5)
    args = parser.parse_args(argv)
    try:
        if args.command == "linkedin":
            asyncio.run(open_linkedin(args.profile_dir))
        else:
            print(json.dumps(asyncio.run(benchmark(args.url, args.samples)), indent=2))
        return 0
    except (RuntimeError, ValueError, OSError, TimeoutError) as exc:
        print(f"agentproof-browser: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
