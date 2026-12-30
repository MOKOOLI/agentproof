from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from agentproof.remote_bridge import (
    InMemoryReplayStore,
    RemoteBridgeDispatcher,
    RemoteBridgeError,
    make_command,
)


class FakeRelay:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    async def status(self):
        self.calls.append(("status", None))
        return {"site": "LinkedIn", "mode": "read_only"}

    async def navigate(self, url: str):
        self.calls.append(("navigate", url))
        return {"ok": True, "url": url}

    async def read_page(self):
        self.calls.append(("read_page", None))
        return {"title": "Example", "text": "Visible content"}


def build_dispatcher(*, relay=None, clock=None):
    relay = relay or FakeRelay()
    dispatcher = RemoteBridgeDispatcher(
        relay,
        signing_key=b"b" * 32,
        tenant_id="tenant-a",
        run_id="run-a",
        replay_store=InMemoryReplayStore(),
        clock=clock or (lambda: datetime.now(UTC)),
    )
    return dispatcher, relay


def encoded(command) -> str:
    return json.dumps(command, separators=(",", ":"), ensure_ascii=False)


def test_remote_bridge_dispatches_only_allowlisted_read_only_operations() -> None:
    dispatcher, relay = build_dispatcher()
    command = make_command(
        signing_key=b"b" * 32, tenant_id="tenant-a", run_id="run-a",
        action="navigate", payload={"url": "https://www.linkedin.com/feed/"},
    )
    result = asyncio.run(dispatcher.dispatch(encoded(command)))
    assert result["ok"] is True
    assert result["command_id"] == command["command_id"]
    assert relay.calls == [("navigate", "https://www.linkedin.com/feed/")]


@pytest.mark.parametrize("action", ["status", "read_page"])
def test_remote_bridge_dispatches_read_only_commands(action) -> None:
    dispatcher, relay = build_dispatcher()
    command = make_command(
        signing_key=b"b" * 32, tenant_id="tenant-a", run_id="run-a", action=action,
    )
    result = asyncio.run(dispatcher.dispatch(encoded(command)))
    assert result["ok"] is True
    assert relay.calls == [(action, None)]


def test_remote_bridge_rejects_replayed_command_before_second_side_effect() -> None:
    dispatcher, relay = build_dispatcher()
    command = make_command(
        signing_key=b"b" * 32, tenant_id="tenant-a", run_id="run-a", action="status",
    )
    raw = encoded(command)
    asyncio.run(dispatcher.dispatch(raw))
    with pytest.raises(RemoteBridgeError, match="replay"):
        asyncio.run(dispatcher.dispatch(raw))
    assert relay.calls == [("status", None)]


def test_remote_bridge_rejects_tampered_signature() -> None:
    dispatcher, relay = build_dispatcher()
    command = make_command(
        signing_key=b"b" * 32, tenant_id="tenant-a", run_id="run-a", action="status",
    )
    command["action"] = "navigate"
    with pytest.raises(RemoteBridgeError, match="signature"):
        asyncio.run(dispatcher.dispatch(encoded(command)))
    assert relay.calls == []


def test_remote_bridge_rejects_wrong_tenant_or_run_binding() -> None:
    dispatcher, relay = build_dispatcher()
    command = make_command(
        signing_key=b"b" * 32, tenant_id="another-tenant", run_id="run-a", action="status",
    )
    with pytest.raises(RemoteBridgeError, match="binding"):
        asyncio.run(dispatcher.dispatch(encoded(command)))
    assert relay.calls == []


def test_remote_bridge_rejects_expired_command() -> None:
    now = datetime.now(UTC)
    dispatcher, relay = build_dispatcher(clock=lambda: now + timedelta(seconds=40))
    command = make_command(
        signing_key=b"b" * 32, tenant_id="tenant-a", run_id="run-a",
        action="status", now=now, ttl_seconds=20,
    )
    with pytest.raises(RemoteBridgeError, match="expired"):
        asyncio.run(dispatcher.dispatch(encoded(command)))
    assert relay.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "http://www.linkedin.com/",
        "https://user:pass@www.linkedin.com/",
        "file:///etc/passwd",
        "https:///missing-host",
        "https://linkedin.com:8443/",
        "https://evil.example/",
    ],
)
def test_remote_bridge_rejects_unsafe_navigation_urls(url) -> None:
    dispatcher, relay = build_dispatcher()
    command = make_command(
        signing_key=b"b" * 32, tenant_id="tenant-a", run_id="run-a",
        action="navigate", payload={"url": url},
    )
    with pytest.raises(RemoteBridgeError, match="navigation target"):
        asyncio.run(dispatcher.dispatch(encoded(command)))
    assert relay.calls == []


def test_remote_bridge_rejects_unknown_action_and_unexpected_fields() -> None:
    dispatcher, relay = build_dispatcher()
    command = make_command(
        signing_key=b"b" * 32, tenant_id="tenant-a", run_id="run-a",
        action="delete_account",
    )
    with pytest.raises(RemoteBridgeError, match="not permitted"):
        asyncio.run(dispatcher.dispatch(encoded(command)))
    command = make_command(
        signing_key=b"b" * 32, tenant_id="tenant-a", run_id="run-a", action="status",
    )
    command["admin"] = True
    with pytest.raises(RemoteBridgeError, match="unexpected"):
        asyncio.run(dispatcher.dispatch(encoded(command)))
    assert relay.calls == []


def test_remote_bridge_rejects_payload_for_status() -> None:
    dispatcher, relay = build_dispatcher()
    command = make_command(
        signing_key=b"b" * 32, tenant_id="tenant-a", run_id="run-a",
        action="status", payload={"url": "https://www.linkedin.com/"},
    )
    with pytest.raises(RemoteBridgeError, match="does not accept"):
        asyncio.run(dispatcher.dispatch(encoded(command)))
    assert relay.calls == []


def test_remote_bridge_rejects_oversized_message() -> None:
    dispatcher, relay = build_dispatcher()
    with pytest.raises(RemoteBridgeError, match="size limit"):
        asyncio.run(dispatcher.dispatch(" " * 20_000))
    assert relay.calls == []


def test_remote_bridge_requires_wss_and_long_connect_token() -> None:
    from agentproof.remote_bridge import OutboundRemoteBridge
    dispatcher, _relay = build_dispatcher()
    with pytest.raises(ValueError, match="wss"):
        OutboundRemoteBridge("ws://bridge.example/ws", "x" * 32, dispatcher)
    with pytest.raises(ValueError, match="connect_token"):
        OutboundRemoteBridge("wss://bridge.example/ws", "short", dispatcher)
    with pytest.raises(ValueError, match="wss"):
        OutboundRemoteBridge(
            "wss://bridge.example/ws?token=leaked", "x" * 32, dispatcher,
        )
    with pytest.raises(ValueError, match="connect_token"):
        OutboundRemoteBridge("wss://bridge.example/ws", "x" * 23 + "\n", dispatcher)


def test_outbound_bridge_stops_while_waiting_for_remote_command() -> None:
    from agentproof.remote_bridge import OutboundRemoteBridge

    dispatcher, _relay = build_dispatcher()
    stop = asyncio.Event()
    observed: dict[str, object] = {"headers": None, "recv_cancelled": False, "closed": False}

    class FakeWebSocket:
        async def recv(self):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                observed["recv_cancelled"] = True
                raise

        async def send(self, _message):
            raise AssertionError("no command should be sent")

    class FakeConnection:
        async def __aenter__(self):
            stop.set()
            return FakeWebSocket()

        async def __aexit__(self, *_args):
            observed["closed"] = True

    def connector(uri, **kwargs):
        assert uri == "wss://bridge.example/ws"
        observed["headers"] = kwargs["additional_headers"]
        return FakeConnection()

    bridge = OutboundRemoteBridge(
        "wss://bridge.example/ws", "x" * 32, dispatcher, connector=connector,
    )
    asyncio.run(bridge.run_forever(stop))

    assert observed["headers"] == {"Authorization": "Bearer " + "x" * 32}
    assert observed["recv_cancelled"] is True
    assert observed["closed"] is True
