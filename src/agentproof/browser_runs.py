"""Tenant-scoped durable browser run lifecycle and event ledger.

This SQLite implementation is intended for local/single-host prototypes. It
provides durable state and event sequencing, not a distributed worker queue.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import uuid
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any


class BrowserRunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


_TERMINAL = {
    BrowserRunStatus.SUCCEEDED,
    BrowserRunStatus.FAILED,
    BrowserRunStatus.CANCELLED,
}
_TRANSITIONS = {
    BrowserRunStatus.QUEUED: {BrowserRunStatus.RUNNING, BrowserRunStatus.CANCELLED},
    BrowserRunStatus.RUNNING: {
        BrowserRunStatus.AWAITING_APPROVAL,
        BrowserRunStatus.SUCCEEDED,
        BrowserRunStatus.FAILED,
        BrowserRunStatus.CANCELLED,
    },
    BrowserRunStatus.AWAITING_APPROVAL: {
        BrowserRunStatus.RUNNING,
        BrowserRunStatus.FAILED,
        BrowserRunStatus.CANCELLED,
    },
}
_EVENT_TYPE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
MAX_EVENT_BYTES = 65_536


class IdempotencyConflictError(ValueError):
    """A scoped idempotency key was reused for a different request."""



@dataclass(frozen=True, slots=True)
class BrowserRun:
    run_id: str
    tenant_id: str
    created_by: str
    agent_slug: str
    agent_version: str
    status: BrowserRunStatus
    created_at: str
    updated_at: str
    max_actions: int
    max_duration_seconds: int
    max_page_chars: int
    actions_used: int
    cancel_requested: bool
    error: str | None


@dataclass(frozen=True, slots=True)
class BrowserRunEvent:
    run_id: str
    tenant_id: str
    sequence: int
    event_type: str
    payload_json: str
    created_at: str

    @property
    def payload(self) -> dict[str, Any]:
        value = json.loads(self.payload_json)
        if not isinstance(value, dict):
            raise ValueError("stored browser run event payload is not an object")
        return value


class SQLiteBrowserRunStore:
    """Durable tenant-scoped run state, bounded budgets, and append-only events."""

    def __init__(self, database: str | Path, *, timeout_seconds: float = 10.0) -> None:
        self.database = str(database)
        if self.database == ":memory:":
            raise ValueError("SQLiteBrowserRunStore requires a file-backed database")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a finite number greater than zero")
        self.timeout_seconds = timeout_seconds
        with closing(self._connect()) as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS agentproof_browser_runs (
                    run_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    agent_slug TEXT NOT NULL,
                    agent_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    max_actions INTEGER NOT NULL CHECK (max_actions > 0),
                    max_duration_seconds INTEGER NOT NULL CHECK (max_duration_seconds > 0),
                    max_page_chars INTEGER NOT NULL CHECK (max_page_chars > 0),
                    actions_used INTEGER NOT NULL DEFAULT 0 CHECK (actions_used >= 0),
                    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_agentproof_runs_tenant_created
                    ON agentproof_browser_runs(tenant_id, created_at);
                CREATE TABLE IF NOT EXISTS agentproof_browser_run_events (
                    run_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL CHECK (sequence > 0),
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, sequence),
                    FOREIGN KEY (run_id) REFERENCES agentproof_browser_runs(run_id)
                );
                CREATE INDEX IF NOT EXISTS idx_agentproof_run_events_tenant
                    ON agentproof_browser_run_events(tenant_id, run_id, sequence);
                CREATE TABLE IF NOT EXISTS agentproof_browser_idempotency (
                    tenant_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    key_digest TEXT NOT NULL CHECK (length(key_digest) = 64),
                    request_digest TEXT NOT NULL CHECK (length(request_digest) = 64),
                    run_id TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, user_id, key_digest),
                    FOREIGN KEY (run_id) REFERENCES agentproof_browser_runs(run_id)
                );
                """
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database,
            timeout=self.timeout_seconds,
            isolation_level=None,
        )
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {int(self.timeout_seconds * 1000)}")
        return connection

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()

    @staticmethod
    def _validate_identity(tenant_id: str, user_id: str) -> None:
        for name, value in (("tenant_id", tenant_id), ("user_id", user_id)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")

    @staticmethod
    def _event_payload(payload: Mapping[str, Any]) -> str:
        if not isinstance(payload, Mapping):
            raise ValueError("event payload must be a mapping")
        try:
            encoded = json.dumps(
                dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("event payload must contain JSON-compatible values") from exc
        if len(encoded.encode("utf-8")) > MAX_EVENT_BYTES:
            raise ValueError("event payload exceeds 64 KiB")
        return encoded

    @classmethod
    def _append_event(
        cls,
        connection: sqlite3.Connection,
        tenant_id: str,
        run_id: str,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> BrowserRunEvent:
        if not isinstance(event_type, str) or not _EVENT_TYPE.fullmatch(event_type):
            raise ValueError("event_type must be a lowercase event identifier")
        payload_json = cls._event_payload(payload)
        row = connection.execute(
            """
            SELECT COALESCE(MAX(sequence), 0) + 1
            FROM agentproof_browser_run_events
            WHERE run_id = ? AND tenant_id = ?
            """,
            (run_id, tenant_id),
        ).fetchone()
        sequence = int(row[0])
        created_at = cls._now()
        connection.execute(
            """
            INSERT INTO agentproof_browser_run_events (
                run_id, tenant_id, sequence, event_type, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, tenant_id, sequence, event_type, payload_json, created_at),
        )
        return BrowserRunEvent(
            run_id, tenant_id, sequence, event_type, payload_json, created_at
        )

    @staticmethod
    def _run_from_row(row: tuple[Any, ...]) -> BrowserRun:
        return BrowserRun(
            run_id=row[0],
            tenant_id=row[1],
            created_by=row[2],
            agent_slug=row[3],
            agent_version=row[4],
            status=BrowserRunStatus(row[5]),
            created_at=row[6],
            updated_at=row[7],
            max_actions=row[8],
            max_duration_seconds=row[9],
            max_page_chars=row[10],
            actions_used=row[11],
            cancel_requested=bool(row[12]),
            error=row[13],
        )

    def create_run(
        self,
        tenant_id: str,
        created_by: str,
        agent_slug: str,
        agent_version: str,
        *,
        max_actions: int = 100,
        max_duration_seconds: int = 900,
        max_page_chars: int = 12_000,
    ) -> BrowserRun:
        self._validate_identity(tenant_id, created_by)
        for name, value, maximum in (
            ("max_actions", max_actions, 10_000),
            ("max_duration_seconds", max_duration_seconds, 86_400),
            ("max_page_chars", max_page_chars, 100_000),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
                raise ValueError(f"{name} must be an integer between 1 and {maximum}")
        for name, text_value in (("agent_slug", agent_slug), ("agent_version", agent_version)):
            if not isinstance(text_value, str) or not text_value.strip():
                raise ValueError(f"{name} must be a non-empty string")

        run_id = uuid.uuid4().hex
        now = self._now()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO agentproof_browser_runs (
                    run_id, tenant_id, created_by, agent_slug, agent_version,
                    status, created_at, updated_at, max_actions,
                    max_duration_seconds, max_page_chars
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id, tenant_id, created_by, agent_slug, agent_version,
                    BrowserRunStatus.QUEUED.value, now, now, max_actions,
                    max_duration_seconds, max_page_chars,
                ),
            )
            self._append_event(
                connection,
                tenant_id,
                run_id,
                "run.created",
                {
                    "agent_slug": agent_slug,
                    "agent_version": agent_version,
                    "max_actions": max_actions,
                    "max_duration_seconds": max_duration_seconds,
                    "max_page_chars": max_page_chars,
                },
            )
            connection.commit()
        result = self.get_run(tenant_id, run_id)
        if result is None:
            raise RuntimeError("created browser run could not be retrieved")
        return result

    def create_run_idempotent(
        self,
        tenant_id: str,
        created_by: str,
        agent_slug: str,
        agent_version: str,
        *,
        key_digest: str,
        request_digest: str,
        max_actions: int = 100,
        max_duration_seconds: int = 900,
        max_page_chars: int = 12_000,
    ) -> tuple[BrowserRun, bool]:
        """Create or replay a run atomically for one tenant/user/key scope."""
        self._validate_identity(tenant_id, created_by)
        for name, digest in (("key_digest", key_digest), ("request_digest", request_digest)):
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError(f"{name} must be a lowercase SHA-256 digest")
        for name, value, maximum in (
            ("max_actions", max_actions, 10_000),
            ("max_duration_seconds", max_duration_seconds, 86_400),
            ("max_page_chars", max_page_chars, 100_000),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
                raise ValueError(f"{name} must be an integer between 1 and {maximum}")
        for name, text_value in (("agent_slug", agent_slug), ("agent_version", agent_version)):
            if not isinstance(text_value, str) or not text_value.strip():
                raise ValueError(f"{name} must be a non-empty string")

        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    """SELECT request_digest, run_id
                    FROM agentproof_browser_idempotency
                    WHERE tenant_id=? AND user_id=? AND key_digest=?""",
                    (tenant_id, created_by, key_digest),
                ).fetchone()
                if existing is not None:
                    if existing[0] != request_digest:
                        raise IdempotencyConflictError(
                            "Idempotency-Key was already used for a different request"
                        )
                    row = connection.execute(
                        """SELECT run_id, tenant_id, created_by, agent_slug, agent_version,
                                  status, created_at, updated_at, max_actions,
                                  max_duration_seconds, max_page_chars, actions_used,
                                  cancel_requested, error
                           FROM agentproof_browser_runs WHERE tenant_id=? AND run_id=?""",
                        (tenant_id, existing[1]),
                    ).fetchone()
                    if row is None:
                        raise RuntimeError("idempotency record references a missing browser run")
                    connection.commit()
                    return self._run_from_row(row), True

                run_id = uuid.uuid4().hex
                now = self._now()
                connection.execute(
                    """INSERT INTO agentproof_browser_runs (
                        run_id, tenant_id, created_by, agent_slug, agent_version,
                        status, created_at, updated_at, max_actions,
                        max_duration_seconds, max_page_chars
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        run_id, tenant_id, created_by, agent_slug, agent_version,
                        BrowserRunStatus.QUEUED.value, now, now, max_actions,
                        max_duration_seconds, max_page_chars,
                    ),
                )
                self._append_event(
                    connection, tenant_id, run_id, "run.created",
                    {
                        "agent_slug": agent_slug,
                        "agent_version": agent_version,
                        "max_actions": max_actions,
                        "max_duration_seconds": max_duration_seconds,
                        "max_page_chars": max_page_chars,
                    },
                )
                expires_at = (datetime.now(UTC) + timedelta(days=30)).isoformat()
                connection.execute(
                    """INSERT INTO agentproof_browser_idempotency (
                        tenant_id, user_id, key_digest, request_digest, run_id,
                        created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (tenant_id, created_by, key_digest, request_digest, run_id, now, expires_at),
                )
                row = connection.execute(
                    """SELECT run_id, tenant_id, created_by, agent_slug, agent_version,
                              status, created_at, updated_at, max_actions,
                              max_duration_seconds, max_page_chars, actions_used,
                              cancel_requested, error
                       FROM agentproof_browser_runs WHERE tenant_id=? AND run_id=?""",
                    (tenant_id, run_id),
                ).fetchone()
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        if row is None:
            raise RuntimeError("created browser run could not be retrieved")
        return self._run_from_row(row), False

    def get_run(self, tenant_id: str, run_id: str) -> BrowserRun | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT run_id, tenant_id, created_by, agent_slug, agent_version,
                       status, created_at, updated_at, max_actions,
                       max_duration_seconds, max_page_chars, actions_used,
                       cancel_requested, error
                FROM agentproof_browser_runs
                WHERE tenant_id = ? AND run_id = ?
                """,
                (tenant_id, run_id),
            ).fetchone()
        return self._run_from_row(row) if row else None

    def list_runs(
        self,
        tenant_id: str,
        *,
        created_by: str | None = None,
        limit: int = 50,
        before: tuple[str, str] | None = None,
    ) -> tuple[BrowserRun, ...]:
        """List tenant runs with optional creator scope and stable keyset pagination."""
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id must be a non-empty string")
        if created_by is not None and (
            not isinstance(created_by, str) or not created_by.strip()
        ):
            raise ValueError("created_by must be a non-empty string when supplied")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be an integer between 1 and 200")
        if before is not None:
            if (
                not isinstance(before, tuple)
                or len(before) != 2
                or any(not isinstance(value, str) or not value.strip() for value in before)
            ):
                raise ValueError("before must contain a timestamp and run ID")
        clauses = ["tenant_id = ?"]
        parameters: list[Any] = [tenant_id]
        if created_by is not None:
            clauses.append("created_by = ?")
            parameters.append(created_by)
        if before is not None:
            clauses.append("(created_at < ? OR (created_at = ? AND run_id < ?))")
            parameters.extend((before[0], before[0], before[1]))
        where = " AND ".join(clauses)
        parameters.append(limit)
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"""
                SELECT run_id, tenant_id, created_by, agent_slug, agent_version,
                       status, created_at, updated_at, max_actions,
                       max_duration_seconds, max_page_chars, actions_used,
                       cancel_requested, error
                FROM agentproof_browser_runs
                WHERE {where}
                ORDER BY created_at DESC, run_id DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return tuple(self._run_from_row(row) for row in rows)

    def transition(
        self,
        tenant_id: str,
        run_id: str,
        target: BrowserRunStatus,
        *,
        error: str | None = None,
    ) -> BrowserRun:
        if not isinstance(target, BrowserRunStatus):
            raise ValueError("target must be a BrowserRunStatus")
        if error is not None and (not isinstance(error, str) or len(error) > 2000):
            raise ValueError("error must be a string of at most 2000 characters")
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT status, cancel_requested FROM agentproof_browser_runs
                WHERE tenant_id = ? AND run_id = ?
                """,
                (tenant_id, run_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError("browser run not found")
            current = BrowserRunStatus(row[0])
            if target not in _TRANSITIONS.get(current, set()):
                connection.rollback()
                raise ValueError(f"invalid browser run transition: {current.value} -> {target.value}")
            if row[1] and target is not BrowserRunStatus.CANCELLED:
                connection.rollback()
                raise RuntimeError("run cancellation has been requested")
            now = self._now()
            connection.execute(
                """
                UPDATE agentproof_browser_runs
                SET status = ?, updated_at = ?, error = ?
                WHERE tenant_id = ? AND run_id = ?
                """,
                (target.value, now, error, tenant_id, run_id),
            )
            self._append_event(
                connection,
                tenant_id,
                run_id,
                "run.status_changed",
                {"from": current.value, "to": target.value, "error": error},
            )
            connection.commit()
        result = self.get_run(tenant_id, run_id)
        if result is None:
            raise RuntimeError("browser run disappeared after transition")
        return result

    def pause_for_approval(
        self, tenant_id: str, run_id: str, payload: Mapping[str, Any]
    ) -> BrowserRun:
        """Atomically pause a running job and persist its exact step checkpoint."""
        self._event_payload(payload)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT status, cancel_requested FROM agentproof_browser_runs
                   WHERE tenant_id = ? AND run_id = ?""",
                (tenant_id, run_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError("browser run not found")
            current = BrowserRunStatus(row[0])
            if current is not BrowserRunStatus.RUNNING or bool(row[1]):
                connection.rollback()
                raise ValueError("only an active running browser run can pause for approval")
            now = self._now()
            connection.execute(
                """UPDATE agentproof_browser_runs
                   SET status = ?, updated_at = ?
                   WHERE tenant_id = ? AND run_id = ?""",
                (BrowserRunStatus.AWAITING_APPROVAL.value, now, tenant_id, run_id),
            )
            self._append_event(
                connection, tenant_id, run_id, "run.status_changed",
                {"from": current.value, "to": BrowserRunStatus.AWAITING_APPROVAL.value,
                 "error": None},
            )
            self._append_event(
                connection, tenant_id, run_id, "worker.approval_required", payload
            )
            connection.commit()
        result = self.get_run(tenant_id, run_id)
        if result is None:
            raise RuntimeError("paused browser run could not be retrieved")
        return result

    def append_event(
        self,
        tenant_id: str,
        run_id: str,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> BrowserRunEvent:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT status FROM agentproof_browser_runs
                WHERE tenant_id = ? AND run_id = ?
                """,
                (tenant_id, run_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError("browser run not found")
            if BrowserRunStatus(row[0]) in _TERMINAL:
                connection.rollback()
                raise ValueError("cannot append events to a terminal browser run")
            event = self._append_event(connection, tenant_id, run_id, event_type, payload)
            connection.execute(
                "UPDATE agentproof_browser_runs SET updated_at = ? WHERE run_id = ?",
                (event.created_at, run_id),
            )
            connection.commit()
        return event

    def consume_action_budget(self, tenant_id: str, run_id: str) -> BrowserRun:
        """Atomically consume one action slot; cancellation and exhaustion fail closed."""
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT status, cancel_requested, actions_used, max_actions,
                       created_at, max_duration_seconds
                FROM agentproof_browser_runs
                WHERE tenant_id = ? AND run_id = ?
                """,
                (tenant_id, run_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError("browser run not found")
            status = BrowserRunStatus(row[0])
            if status is not BrowserRunStatus.RUNNING:
                connection.rollback()
                raise RuntimeError("browser run is not running")
            if row[1]:
                connection.rollback()
                raise RuntimeError("run cancellation has been requested")
            if row[2] >= row[3]:
                connection.rollback()
                raise RuntimeError("browser run action budget exhausted")
            created_at = datetime.fromisoformat(row[4])
            elapsed = (datetime.now(UTC) - created_at).total_seconds()
            if elapsed > row[5]:
                connection.rollback()
                raise RuntimeError("browser run duration budget exhausted")
            used = int(row[2]) + 1
            now = self._now()
            connection.execute(
                """
                UPDATE agentproof_browser_runs
                SET actions_used = ?, updated_at = ?
                WHERE tenant_id = ? AND run_id = ?
                """,
                (used, now, tenant_id, run_id),
            )
            self._append_event(
                connection,
                tenant_id,
                run_id,
                "run.action_budget_consumed",
                {"actions_used": used, "max_actions": int(row[3])},
            )
            connection.commit()
        result = self.get_run(tenant_id, run_id)
        if result is None:
            raise RuntimeError("browser run disappeared after budget consumption")
        return result

    def request_cancel(self, tenant_id: str, run_id: str) -> BrowserRun:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT status FROM agentproof_browser_runs
                WHERE tenant_id = ? AND run_id = ?
                """,
                (tenant_id, run_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError("browser run not found")
            current = BrowserRunStatus(row[0])
            if current in _TERMINAL:
                connection.rollback()
                raise ValueError("terminal browser runs cannot be cancelled")
            now = self._now()
            target = (
                BrowserRunStatus.CANCELLED
                if current is BrowserRunStatus.QUEUED
                else current
            )
            connection.execute(
                """
                UPDATE agentproof_browser_runs
                SET status = ?, cancel_requested = 1, updated_at = ?
                WHERE tenant_id = ? AND run_id = ?
                """,
                (target.value, now, tenant_id, run_id),
            )
            self._append_event(
                connection,
                tenant_id,
                run_id,
                "run.cancelled" if target is BrowserRunStatus.CANCELLED else "run.cancel_requested",
                {"status": target.value},
            )
            connection.commit()
        result = self.get_run(tenant_id, run_id)
        if result is None:
            raise RuntimeError("browser run disappeared after cancellation request")
        return result

    def list_events(
        self,
        tenant_id: str,
        run_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> tuple[BrowserRunEvent, ...]:
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer between 1 and 500")
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT e.run_id, e.tenant_id, e.sequence, e.event_type,
                       e.payload_json, e.created_at
                FROM agentproof_browser_run_events e
                JOIN agentproof_browser_runs r
                  ON r.run_id = e.run_id AND r.tenant_id = e.tenant_id
                WHERE e.tenant_id = ? AND e.run_id = ? AND e.sequence > ?
                ORDER BY e.sequence
                LIMIT ?
                """,
                (tenant_id, run_id, after_sequence, limit),
            ).fetchall()
        return tuple(BrowserRunEvent(*row) for row in rows)
