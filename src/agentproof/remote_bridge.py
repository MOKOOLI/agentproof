"""Authenticated outbound bridge for a user-owned local browser relay.

The bridge initiates an outbound WSS connection; it never exposes localhost or
opens an inbound listener. Commands are HMAC-signed, short-lived, tenant/run
bound, replay-protected, and restricted to the relay's read-only API.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import ssl
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import urlparse

from agentproof.egress_policy import normalize_hostname


class RemoteBridgeError(ValueError):
    """Raised when a remote bridge command is invalid or unauthorized."""


class ReplayStore(Protocol):
    """Atomically records a command nonce until its expiry."""

    def consume(self, *, tenant_id: str, run_id: str, nonce: str, expires_at: datetime) -> bool:
        """Return False if this nonce was already consumed."""


class InMemoryReplayStore:
    """Process-local replay guard for development and tests only.

    Hosted deployments must inject a durable shared store with an atomic
    uniqueness constraint. This class is not safe across multiple processes.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: dict[tuple[str, str, str], datetime] = {}

    def consume(self, *, tenant_id: str, run_id: str, nonce: str, expires_at: datetime) -> bool:
        key = (tenant_id, run_id, nonce)
        now = datetime.now(UTC)
        with self._lock:
            self._seen = {item: expiry for item, expiry in self._seen.items() if expiry > now}
            if key in self._seen:
                return False
            self._seen[key] = expires_at.astimezone(UTC)
            return True


class ReadOnlyRelay(Protocol):
    """Narrow adapter over the authenticated local browser relay."""

    async def status(self) -> Mapping[str, Any]: ...
    async def navigate(self, url: str) -> Mapping[str, Any]: ...
    async def read_page(self) -> Mapping[str, Any]: ...


def _utc(value: str) -> datetime:
    if not isinstance(value, str) or len(value) > 40:
        raise RemoteBridgeError("invalid timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RemoteBridgeError("invalid timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise RemoteBridgeError("timestamp must include a timezone")
    return parsed.astimezone(UTC)


def _canonical(command: Mapping[str, Any]) -> bytes:
    unsigned = {key: value for key, value in command.items() if key != "signature"}
    try:
        return json.dumps(
            unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise RemoteBridgeError("command is not canonical JSON data") from exc


def sign_command(command: Mapping[str, Any], *, signing_key: bytes) -> dict[str, Any]:
    """Return a copy of a command envelope with its HMAC-SHA256 signature."""
    if not isinstance(signing_key, bytes) or len(signing_key) < 32:
        raise ValueError("signing_key must contain at least 32 bytes")
    result = dict(command)
    result.pop("signature", None)
    result["signature"] = hmac.new(signing_key, _canonical(result), hashlib.sha256).hexdigest()
    return result


def make_command(
    *,
    signing_key: bytes,
    tenant_id: str,
    run_id: str,
    action: str,
    payload: Mapping[str, Any] | None = None,
    ttl_seconds: int = 30,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Create a signed command envelope for integration tests and trusted servers."""
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= 60:
        raise ValueError("ttl_seconds must be between 1 and 60")
    issued = now or datetime.now(UTC)
    if issued.tzinfo is None or issued.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    issued = issued.astimezone(UTC)
    envelope = {
        "version": 1,
        "command_id": secrets.token_urlsafe(18),
        "tenant_id": tenant_id,
        "run_id": run_id,
        "action": action,
        "payload": dict(payload or {}),
        "issued_at": issued.isoformat(),
        "expires_at": (issued + timedelta(seconds=ttl_seconds)).isoformat(),
        "nonce": secrets.token_urlsafe(24),
    }
    return sign_command(envelope, signing_key=signing_key)


class RemoteBridgeDispatcher:
    """Validate remote commands and dispatch only safe relay operations."""

    _ACTIONS = frozenset({"status", "navigate", "read_page"})
    _REQUIRED = frozenset({
        "version", "command_id", "tenant_id", "run_id", "action", "payload",
        "issued_at", "expires_at", "nonce", "signature",
    })

    def __init__(
        self,
        relay: ReadOnlyRelay,
        *,
        signing_key: bytes,
        tenant_id: str,
        run_id: str,
        replay_store: ReplayStore,
        allowed_hosts: tuple[str, ...] = ("linkedin.com", "www.linkedin.com"),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_message_bytes: int = 16_384,
        max_result_bytes: int = 64_000,
        clock_skew_seconds: int = 10,
    ) -> None:
        if not isinstance(signing_key, bytes) or len(signing_key) < 32:
            raise ValueError("signing_key must contain at least 32 bytes")
        if not tenant_id or not run_id:
            raise ValueError("tenant_id and run_id are required")
        if not callable(getattr(replay_store, "consume", None)):
            raise TypeError("replay_store must provide consume()")
        if not allowed_hosts:
            raise ValueError("allowed_hosts must not be empty")
        self.allowed_hosts = frozenset(normalize_hostname(host) for host in allowed_hosts)
        if not 1024 <= max_message_bytes <= 1_048_576:
            raise ValueError("max_message_bytes is outside the supported range")
        if not 1024 <= max_result_bytes <= 1_048_576:
            raise ValueError("max_result_bytes is outside the supported range")
        if isinstance(clock_skew_seconds, bool) or not 0 <= clock_skew_seconds <= 60:
            raise ValueError("clock_skew_seconds must be between 0 and 60")
        self.relay = relay
        self.signing_key = signing_key
        self.tenant_id = tenant_id
        self.run_id = run_id
        self.replay_store = replay_store
        self.clock = clock
        self.max_message_bytes = max_message_bytes
        self.max_result_bytes = max_result_bytes
        self.clock_skew_seconds = clock_skew_seconds

    def _validate(self, raw: str | bytes) -> tuple[str, Mapping[str, Any], str]:
        if isinstance(raw, bytes):
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RemoteBridgeError("message must be UTF-8") from exc
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > self.max_message_bytes:
            raise RemoteBridgeError("message exceeds the configured size limit")
        try:
            command = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as exc:
            raise RemoteBridgeError("message must be valid JSON") from exc
        if not isinstance(command, dict) or set(command) != self._REQUIRED:
            raise RemoteBridgeError("command envelope has unexpected or missing fields")
        if type(command["version"]) is not int or command["version"] != 1:
            raise RemoteBridgeError("unsupported command version")
        for field in ("command_id", "tenant_id", "run_id", "action", "nonce", "signature"):
            if not isinstance(command[field], str) or not command[field] or len(command[field]) > 256:
                raise RemoteBridgeError(f"invalid {field}")
        if not re.fullmatch(r"[0-9a-f]{64}", command["signature"]):
            raise RemoteBridgeError("invalid command signature encoding")
        if command["tenant_id"] != self.tenant_id or command["run_id"] != self.run_id:
            raise RemoteBridgeError("command tenant or run binding mismatch")
        if command["action"] not in self._ACTIONS:
            raise RemoteBridgeError("action is not permitted by the remote bridge")
        payload = command["payload"]
        if not isinstance(payload, dict):
            raise RemoteBridgeError("payload must be an object")
        expected = hmac.new(self.signing_key, _canonical(command), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, command["signature"]):
            raise RemoteBridgeError("command signature is invalid")

        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise RemoteBridgeError("bridge clock must be timezone-aware")
        now = now.astimezone(UTC)
        issued = _utc(command["issued_at"])
        expires = _utc(command["expires_at"])
        if issued > now + timedelta(seconds=self.clock_skew_seconds):
            raise RemoteBridgeError("command was issued in the future")
        if expires <= now or expires <= issued or expires - issued > timedelta(seconds=60):
            raise RemoteBridgeError("command is expired or has an invalid lifetime")
        if now - issued > timedelta(seconds=60 + self.clock_skew_seconds):
            raise RemoteBridgeError("command is too old")
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", command["nonce"]):
            raise RemoteBridgeError("invalid command nonce")
        if not self.replay_store.consume(
            tenant_id=self.tenant_id, run_id=self.run_id,
            nonce=command["nonce"], expires_at=expires,
        ):
            raise RemoteBridgeError("command replay detected")
        return command["action"], payload, command["command_id"]

    async def dispatch(self, raw: str | bytes) -> dict[str, Any]:
        """Validate, consume replay nonce, then call exactly one read-only relay method."""
        action, payload, command_id = self._validate(raw)
        if action in {"status", "read_page"} and payload:
            raise RemoteBridgeError("this action does not accept a payload")
        if action == "navigate":
            if set(payload) != {"url"} or not isinstance(payload["url"], str):
                raise RemoteBridgeError("navigate requires exactly one URL field")
            parsed = urlparse(payload["url"])
            try:
                hostname = normalize_hostname(parsed.hostname or "")
                port = parsed.port
            except (ValueError, RemoteBridgeError):
                raise RemoteBridgeError("navigation target is invalid") from None
            if (
                parsed.scheme != "https"
                or hostname not in self.allowed_hosts
                or port not in (None, 443)
                or parsed.username
                or parsed.password
            ):
                raise RemoteBridgeError("navigation target is outside the exact HTTPS host allowlist")
            result = await self.relay.navigate(payload["url"])
        elif action == "status":
            result = await self.relay.status()
        else:
            result = await self.relay.read_page()
        response = {"version": 1, "command_id": command_id, "ok": True, "result": dict(result)}
        encoded = json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(encoded) > self.max_result_bytes:
            raise RemoteBridgeError("relay result exceeds the configured size limit")
        return response


class OutboundRemoteBridge:
    """Reconnectable outbound WSS client; no inbound listener or localhost exposure."""

    def __init__(
        self,
        uri: str,
        connect_token: str,
        dispatcher: RemoteBridgeDispatcher,
        *,
        connector: Any | None = None,
        reconnect_delay_seconds: float = 2.0,
    ) -> None:
        parsed = urlparse(uri)
        if (
            parsed.scheme != "wss" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment
        ):
            raise ValueError("remote bridge URI must be a credential-free wss:// URL without query or fragment")
        if not re.fullmatch(r"[A-Za-z0-9._~-]{24,512}", connect_token):
            raise ValueError("connect_token must be a 24-512 character URL-safe token")
        if not 0.1 <= reconnect_delay_seconds <= 60:
            raise ValueError("reconnect_delay_seconds must be between 0.1 and 60")
        self.uri = uri
        self.connect_token = connect_token
        self.dispatcher = dispatcher
        self.connector = connector
        self.reconnect_delay_seconds = reconnect_delay_seconds

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Maintain an outbound authenticated WSS session until stop_event is set."""
        if self.connector is None:
            try:
                from websockets.asyncio.client import connect
            except ImportError as exc:
                raise RuntimeError("Install agentproof[bridge] to use the remote bridge") from exc
            connector = connect
        else:
            connector = self.connector

        while not stop_event.is_set():
            try:
                async with connector(
                    self.uri,
                    additional_headers={"Authorization": f"Bearer {self.connect_token}"},
                    ssl=ssl.create_default_context(),
                    open_timeout=10,
                    close_timeout=5,
                    ping_interval=20,
                    ping_timeout=20,
                    max_size=self.dispatcher.max_message_bytes,
                ) as websocket:
                    receive_task: asyncio.Task[Any] | None = None
                    stop_task: asyncio.Task[bool] | None = None
                    try:
                        stop_task = asyncio.create_task(stop_event.wait())
                        receive_task = asyncio.create_task(websocket.recv())
                        while True:
                            done, _pending = await asyncio.wait(
                                {receive_task, stop_task},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if stop_task in done and stop_task.result():
                                break
                            raw = receive_task.result()
                            try:
                                response = await self.dispatcher.dispatch(raw)
                            except RemoteBridgeError:
                                response = {"version": 1, "ok": False, "error": "command_rejected"}
                            await websocket.send(
                                json.dumps(response, ensure_ascii=False, separators=(",", ":"))
                            )
                            receive_task = asyncio.create_task(websocket.recv())
                    finally:
                        for task in (receive_task, stop_task):
                            if task is not None and not task.done():
                                task.cancel()
                                try:
                                    await task
                                except asyncio.CancelledError:
                                    pass
            except asyncio.CancelledError:
                raise
            except Exception:
                if stop_event.is_set():
                    break
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=self.reconnect_delay_seconds)
                except TimeoutError:
                    continue
