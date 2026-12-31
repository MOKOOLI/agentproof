"""Operations CLI for the audited browser-execution kill switch."""
from __future__ import annotations

import argparse
import os

from agentproof.control_plane import PostgresBrowserExecutionGate


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Enable or disable AgentProof browser execution."
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--enable-browser-execution", action="store_true")
    action.add_argument("--disable-browser-execution", action="store_true")
    parser.add_argument("--actor", required=True, help="Operations actor identifier")
    parser.add_argument("--reason", required=True, help="Audited change reason")
    args = parser.parse_args()

    dsn = os.environ.get("AGENTPROOF_CONTROL_PLANE_OPS_DSN", "")
    if not dsn:
        raise SystemExit("Set AGENTPROOF_CONTROL_PLANE_OPS_DSN to the operations-only DSN.")

    enabled = bool(args.enable_browser_execution)
    gate = PostgresBrowserExecutionGate(dsn)
    gate.set_enabled(enabled, actor_id=args.actor, reason=args.reason)
    state = "enabled" if enabled else "disabled"
    print(f"browser_execution_enabled={state}")
