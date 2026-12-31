"""PostgreSQL tenant-scoped browser run store with atomic outbox creation."""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from agentproof.browser_runs import (
    MAX_EVENT_BYTES,
    BrowserRun,
    BrowserRunEvent,
    BrowserRunStatus,
    IdempotencyConflictError,
    _EVENT_TYPE,
    _TERMINAL,
    _TRANSITIONS,
)


class PostgresBrowserRunStore:
    """Multi-host browser run ledger; every operation is scoped by PostgreSQL RLS.

    Run creation, its initial audit event, and its outbox notification commit
    atomically. Tenant identity must be resolved by trusted application code.
    """

    def __init__(
        self,
        dsn: str,
        *,
        connect_timeout: int = 10,
        runs_table: str = "agentproof_browser_runs",
        events_table: str = "agentproof_browser_run_events",
        outbox_table: str = "agentproof_browser_outbox",
    ) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn must be a non-empty PostgreSQL connection string")
        if isinstance(connect_timeout, bool) or not isinstance(connect_timeout, int) or connect_timeout <= 0:
            raise ValueError("connect_timeout must be a positive integer")
        for name, value in (
            ("runs_table", runs_table),
            ("events_table", events_table),
            ("outbox_table", outbox_table),
        ):
            if not isinstance(value, str) or not re.fullmatch(r"agentproof_[a-z0-9_]{1,40}", value):
                raise ValueError(f"{name} must be a safe agentproof_ SQL identifier")
        try:
            import psycopg
        except ImportError as exc:
            raise ImportError(
                "PostgresBrowserRunStore requires psycopg; install agentproof[postgres]"
            ) from exc
        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self.runs_table = runs_table
        self.events_table = events_table
        self.outbox_table = outbox_table
        self._connect: Any = psycopg.connect

    @contextmanager
    def _tenant_connection(self, tenant_id: str) -> Iterator[Any]:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id must be a non-empty string")
        with self._connect(self.dsn, connect_timeout=self.connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('agentproof.tenant_id', %s, true)",
                    (tenant_id,),
                )
            yield connection

    @staticmethod
    def _validate_identity(tenant_id: str, user_id: str) -> None:
        for name, value in (("tenant_id", tenant_id), ("user_id", user_id)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")

    @staticmethod
    def _now() -> datetime:
        return datetime.now(UTC)

    @staticmethod
    def _event_payload(payload: Mapping[str, Any]) -> str:
        if not isinstance(payload, Mapping):
            raise ValueError("event payload must be a mapping")
        try:
            encoded = json.dumps(
                dict(payload), sort_keys=True, separators=(",", ":"),
                ensure_ascii=False, allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("event payload must contain JSON-compatible values") from exc
        if len(encoded.encode("utf-8")) > MAX_EVENT_BYTES:
            raise ValueError("event payload exceeds 64 KiB")
        return encoded

    @staticmethod
    def _run_from_row(row: tuple[Any, ...]) -> BrowserRun:
        return BrowserRun(
            run_id=row[0],
            tenant_id=row[1],
            created_by=row[2],
            agent_slug=row[3],
            agent_version=row[4],
            status=BrowserRunStatus(row[5]),
            created_at=row[6].isoformat(),
            updated_at=row[7].isoformat(),
            max_actions=row[8],
            max_duration_seconds=row[9],
            max_page_chars=row[10],
            actions_used=row[11],
            cancel_requested=bool(row[12]),
            error=row[13],
        )

    @staticmethod
    def _event_from_row(row: tuple[Any, ...]) -> BrowserRunEvent:
        payload = row[4]
        payload_json = (
            payload if isinstance(payload, str)
            else json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        )
        return BrowserRunEvent(
            run_id=row[0],
            tenant_id=row[1],
            sequence=row[2],
            event_type=row[3],
            payload_json=payload_json,
            created_at=row[5].isoformat(),
        )

    def _append_event(
        self,
        cursor: Any,
        tenant_id: str,
        run_id: str,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> BrowserRunEvent:
        if not isinstance(event_type, str) or not _EVENT_TYPE.fullmatch(event_type):
            raise ValueError("event_type must be a lowercase event identifier")
        payload_json = self._event_payload(payload)
        cursor.execute(
            f"SELECT COALESCE(MAX(sequence), 0) + 1 FROM {self.events_table} "
            "WHERE tenant_id = %s AND run_id = %s",
            (tenant_id, run_id),
        )
        sequence = int(cursor.fetchone()[0])
        created_at = self._now()
        cursor.execute(
            f"""
            INSERT INTO {self.events_table} (
                tenant_id, run_id, sequence, event_type, payload, created_at
            ) VALUES (%s, %s, %s, %s, %s::jsonb, %s)
            """,
            (tenant_id, run_id, sequence, event_type, payload_json, created_at),
        )
        return BrowserRunEvent(
            run_id, tenant_id, sequence, event_type, payload_json, created_at.isoformat()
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
        with self._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    INSERT INTO {self.runs_table} (
                        tenant_id, run_id, created_by, agent_slug, agent_version,
                        status, created_at, updated_at, max_actions,
                        max_duration_seconds, max_page_chars
                    ) VALUES (%s, %s, %s, %s, %s, 'queued', %s, %s, %s, %s, %s)
                    """,
                    (
                        tenant_id, run_id, created_by, agent_slug, agent_version,
                        now, now, max_actions, max_duration_seconds, max_page_chars,
                    ),
                )
                self._append_event(
                    cursor, tenant_id, run_id, "run.created",
                    {
                        "agent_slug": agent_slug,
                        "agent_version": agent_version,
                        "max_actions": max_actions,
                        "max_duration_seconds": max_duration_seconds,
                        "max_page_chars": max_page_chars,
                    },
                )
                cursor.execute(
                    f"""
                    INSERT INTO {self.outbox_table} (
                        outbox_id, tenant_id, run_id, event_type
                    ) VALUES (%s, %s, %s, 'browser.run.requested')
                    """,
                    (uuid.uuid4().hex, tenant_id, run_id),
                )
        result = self.get_run(tenant_id, run_id)
        if result is None:
            raise RuntimeError("created browser run could not be retrieved")
        return result

    @staticmethod
    def _validate_idempotency_digests(key_digest: str, request_digest: str) -> None:
        for name, value in (("key_digest", key_digest), ("request_digest", request_digest)):
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError(f"{name} must be a lowercase SHA-256 digest")

    @staticmethod
    def _lock_idempotency_key(
        cursor: Any, tenant_id: str, user_id: str, key_digest: str
    ) -> None:
        lock_identity = chr(31).join((tenant_id, user_id, key_digest))
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (lock_identity,),
        )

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
        """Create/replay a run under a PostgreSQL transaction-scoped key lock."""
        self._validate_identity(tenant_id, created_by)
        self._validate_idempotency_digests(key_digest, request_digest)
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

        replay_run_id: str | None = None
        run_id = uuid.uuid4().hex
        now = self._now()
        with self._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                self._lock_idempotency_key(cursor, tenant_id, created_by, key_digest)
                cursor.execute(
                    """SELECT request_digest, run_id FROM agentproof_browser_idempotency
                    WHERE tenant_id=%s AND user_id=%s AND key_digest=%s""",
                    (tenant_id, created_by, key_digest),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    if existing[0].strip() != request_digest:
                        raise IdempotencyConflictError(
                            "Idempotency-Key was already used for a different request"
                        )
                    replay_run_id = existing[1]
                else:
                    cursor.execute(
                        f"""INSERT INTO {self.runs_table} (
                            tenant_id, run_id, created_by, agent_slug, agent_version,
                            status, created_at, updated_at, max_actions,
                            max_duration_seconds, max_page_chars
                        ) VALUES (%s, %s, %s, %s, %s, 'queued', %s, %s, %s, %s, %s)""",
                        (
                            tenant_id, run_id, created_by, agent_slug, agent_version,
                            now, now, max_actions, max_duration_seconds, max_page_chars,
                        ),
                    )
                    self._append_event(
                        cursor, tenant_id, run_id, "run.created",
                        {
                            "agent_slug": agent_slug,
                            "agent_version": agent_version,
                            "max_actions": max_actions,
                            "max_duration_seconds": max_duration_seconds,
                            "max_page_chars": max_page_chars,
                        },
                    )
                    cursor.execute(
                        f"""INSERT INTO {self.outbox_table} (
                            outbox_id, tenant_id, run_id, event_type
                        ) VALUES (%s, %s, %s, 'browser.run.requested')""",
                        (uuid.uuid4().hex, tenant_id, run_id),
                    )
                    cursor.execute(
                        """INSERT INTO agentproof_browser_idempotency (
                            tenant_id, user_id, key_digest, request_digest, run_id, expires_at
                        ) VALUES (%s, %s, %s, %s, %s, %s)""",
                        (
                            tenant_id, created_by, key_digest, request_digest, run_id,
                            now + timedelta(days=30),
                        ),
                    )
        result = self.get_run(tenant_id, replay_run_id or run_id)
        if result is None:
            raise RuntimeError("idempotent browser run could not be retrieved")
        return result, replay_run_id is not None

    def create_run_with_plan(
        self,
        tenant_id: str,
        created_by: str,
        agent_slug: str,
        agent_version: str,
        *,
        plan_store: Any,
        steps: tuple[Any, ...],
        expected_manifest_digest: str,
        max_actions: int = 100,
        max_duration_seconds: int = 900,
        max_page_chars: int = 12_000,
        idempotency_key_digest: str | None = None,
        idempotency_request_digest: str | None = None,
        _return_replayed: bool = False,
    ) -> tuple[Any, ...]:
        """Atomically create run, immutable plan, outbox and optional idempotency record."""
        self._validate_identity(tenant_id, created_by)
        if getattr(plan_store, "dsn", None) != self.dsn:
            raise ValueError("plan_store must use the same database DSN as run_store")
        save_plan = getattr(plan_store, "save_plan_in_transaction", None)
        if not callable(save_plan):
            raise ValueError("plan_store must support transactional plan insertion")
        if (idempotency_key_digest is None) != (idempotency_request_digest is None):
            raise ValueError("both idempotency digests must be supplied together")
        if idempotency_key_digest is not None and idempotency_request_digest is not None:
            self._validate_idempotency_digests(
                idempotency_key_digest, idempotency_request_digest
            )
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
        replay_run_id: str | None = None
        plan: Any | None = None
        with self._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                if idempotency_key_digest is not None:
                    assert idempotency_request_digest is not None
                    self._lock_idempotency_key(
                        cursor, tenant_id, created_by, idempotency_key_digest
                    )
                    cursor.execute(
                        """SELECT request_digest, run_id FROM agentproof_browser_idempotency
                        WHERE tenant_id=%s AND user_id=%s AND key_digest=%s""",
                        (tenant_id, created_by, idempotency_key_digest),
                    )
                    existing = cursor.fetchone()
                    if existing is not None:
                        if existing[0].strip() != idempotency_request_digest:
                            raise IdempotencyConflictError(
                                "Idempotency-Key was already used for a different request"
                            )
                        replay_run_id = existing[1]
                if replay_run_id is None:
                    cursor.execute(
                        f"""INSERT INTO {self.runs_table} (
                            tenant_id, run_id, created_by, agent_slug, agent_version,
                            status, created_at, updated_at, max_actions,
                            max_duration_seconds, max_page_chars
                        ) VALUES (%s, %s, %s, %s, %s, 'queued', %s, %s, %s, %s, %s)""",
                        (
                            tenant_id, run_id, created_by, agent_slug, agent_version,
                            now, now, max_actions, max_duration_seconds, max_page_chars,
                        ),
                    )
                    self._append_event(
                        cursor, tenant_id, run_id, "run.created",
                        {
                            "agent_slug": agent_slug,
                            "agent_version": agent_version,
                            "max_actions": max_actions,
                            "max_duration_seconds": max_duration_seconds,
                            "max_page_chars": max_page_chars,
                        },
                    )
                    plan = save_plan(
                        cursor, tenant_id, run_id, steps,
                        authenticated_user_id=created_by,
                        expected_manifest_digest=expected_manifest_digest,
                    )
                    self._append_event(
                        cursor, tenant_id, run_id, "run.plan_saved",
                        {
                            "plan_digest": plan.plan_digest,
                            "manifest_digest": plan.manifest_digest,
                            "step_count": len(plan.steps),
                        },
                    )
                    cursor.execute(
                        f"""INSERT INTO {self.outbox_table} (
                            outbox_id, tenant_id, run_id, event_type
                        ) VALUES (%s, %s, %s, 'browser.run.requested')""",
                        (uuid.uuid4().hex, tenant_id, run_id),
                    )
                    if idempotency_key_digest is not None:
                        assert idempotency_request_digest is not None
                        cursor.execute(
                            """INSERT INTO agentproof_browser_idempotency (
                                tenant_id, user_id, key_digest, request_digest, run_id, expires_at
                            ) VALUES (%s, %s, %s, %s, %s, %s)""",
                            (
                                tenant_id, created_by, idempotency_key_digest,
                                idempotency_request_digest, run_id, now + timedelta(days=30),
                            ),
                        )
        effective_run_id = replay_run_id or run_id
        result = self.get_run(tenant_id, effective_run_id)
        if result is None:
            raise RuntimeError("created browser run could not be retrieved")
        replayed = replay_run_id is not None
        if replayed:
            plan = plan_store.load_plan(tenant_id, effective_run_id)
        if _return_replayed:
            return result, plan, replayed
        return result, plan

    def create_run_with_plan_idempotent(
        self,
        tenant_id: str,
        created_by: str,
        agent_slug: str,
        agent_version: str,
        *,
        plan_store: Any,
        steps: tuple[Any, ...],
        expected_manifest_digest: str,
        key_digest: str,
        request_digest: str,
        max_actions: int = 100,
        max_duration_seconds: int = 900,
        max_page_chars: int = 12_000,
    ) -> tuple[Any, Any, bool]:
        return self.create_run_with_plan(
            tenant_id, created_by, agent_slug, agent_version,
            plan_store=plan_store,
            steps=steps,
            expected_manifest_digest=expected_manifest_digest,
            max_actions=max_actions,
            max_duration_seconds=max_duration_seconds,
            max_page_chars=max_page_chars,
            idempotency_key_digest=key_digest,
            idempotency_request_digest=request_digest,
            _return_replayed=True,
        )

    def get_run(self, tenant_id: str, run_id: str) -> BrowserRun | None:
        with self._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT run_id, tenant_id, created_by, agent_slug, agent_version,
                           status, created_at, updated_at, max_actions,
                           max_duration_seconds, max_page_chars, actions_used,
                           cancel_requested, error
                    FROM {self.runs_table}
                    WHERE tenant_id = %s AND run_id = %s
                    """,
                    (tenant_id, run_id),
                )
                row = cursor.fetchone()
        return self._run_from_row(row) if row else None

    def list_runs(
        self,
        tenant_id: str,
        *,
        created_by: str | None = None,
        limit: int = 50,
        before: tuple[str, str] | None = None,
    ) -> tuple[BrowserRun, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be an integer between 1 and 200")
        clauses = ["tenant_id = %s"]
        params: list[Any] = [tenant_id]
        if created_by is not None:
            if not isinstance(created_by, str) or not created_by.strip():
                raise ValueError("created_by must be a non-empty string")
            clauses.append("created_by = %s")
            params.append(created_by)
        if before is not None:
            if not isinstance(before, tuple) or len(before) != 2 or any(
                not isinstance(value, str) or not value.strip() for value in before
            ):
                raise ValueError("before must contain a timestamp and run ID")
            try:
                before_time = datetime.fromisoformat(before[0])
            except ValueError as exc:
                raise ValueError("before timestamp must be ISO 8601") from exc
            if before_time.tzinfo is None or before_time.utcoffset() is None:
                raise ValueError("before timestamp must include a timezone")
            clauses.append("(created_at < %s OR (created_at = %s AND run_id < %s))")
            params.extend((before_time, before_time, before[1]))
        params.append(limit)
        with self._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT run_id, tenant_id, created_by, agent_slug, agent_version,
                           status, created_at, updated_at, max_actions,
                           max_duration_seconds, max_page_chars, actions_used,
                           cancel_requested, error
                    FROM {self.runs_table}
                    WHERE {" AND ".join(clauses)}
                    ORDER BY created_at DESC, run_id DESC LIMIT %s
                    """,
                    params,
                )
                rows = cursor.fetchall()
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
        with self._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT status, cancel_requested FROM {self.runs_table} "
                    "WHERE tenant_id = %s AND run_id = %s FOR UPDATE",
                    (tenant_id, run_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise KeyError("browser run not found")
                current = BrowserRunStatus(row[0])
                if target not in _TRANSITIONS.get(current, set()):
                    raise ValueError(f"invalid browser run transition: {current.value} -> {target.value}")
                if row[1] and target is not BrowserRunStatus.CANCELLED:
                    raise RuntimeError("run cancellation has been requested")
                now = self._now()
                cursor.execute(
                    f"UPDATE {self.runs_table} SET status = %s, updated_at = %s, error = %s "
                    "WHERE tenant_id = %s AND run_id = %s",
                    (target.value, now, error, tenant_id, run_id),
                )
                self._append_event(
                    cursor, tenant_id, run_id, "run.status_changed",
                    {"from": current.value, "to": target.value, "error": error},
                )
        result = self.get_run(tenant_id, run_id)
        if result is None:
            raise RuntimeError("browser run disappeared after transition")
        return result

    def pause_for_approval(
        self, tenant_id: str, run_id: str, payload: Mapping[str, Any]
    ) -> BrowserRun:
        """Atomically pause a running job and persist its exact step checkpoint."""
        self._event_payload(payload)
        with self._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT status, cancel_requested FROM {self.runs_table} "
                    "WHERE tenant_id = %s AND run_id = %s FOR UPDATE",
                    (tenant_id, run_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise KeyError("browser run not found")
                current = BrowserRunStatus(row[0])
                if current is not BrowserRunStatus.RUNNING or bool(row[1]):
                    raise ValueError("only an active running browser run can pause for approval")
                now = self._now()
                cursor.execute(
                    f"UPDATE {self.runs_table} SET status = %s, updated_at = %s "
                    "WHERE tenant_id = %s AND run_id = %s",
                    (BrowserRunStatus.AWAITING_APPROVAL.value, now, tenant_id, run_id),
                )
                self._append_event(
                    cursor, tenant_id, run_id, "run.status_changed",
                    {"from": current.value, "to": BrowserRunStatus.AWAITING_APPROVAL.value,
                     "error": None},
                )
                self._append_event(
                    cursor, tenant_id, run_id, "worker.approval_required", payload
                )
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
        with self._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT status FROM {self.runs_table} "
                    "WHERE tenant_id = %s AND run_id = %s FOR UPDATE",
                    (tenant_id, run_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise KeyError("browser run not found")
                if BrowserRunStatus(row[0]) in _TERMINAL:
                    raise ValueError("cannot append events to a terminal browser run")
                event = self._append_event(cursor, tenant_id, run_id, event_type, payload)
                cursor.execute(
                    f"UPDATE {self.runs_table} SET updated_at = %s "
                    "WHERE tenant_id = %s AND run_id = %s",
                    (self._now(), tenant_id, run_id),
                )
        return event

    def consume_action_budget(self, tenant_id: str, run_id: str) -> BrowserRun:
        with self._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT status, cancel_requested, actions_used, max_actions,
                           created_at, max_duration_seconds
                    FROM {self.runs_table}
                    WHERE tenant_id = %s AND run_id = %s FOR UPDATE
                    """,
                    (tenant_id, run_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise KeyError("browser run not found")
                status = BrowserRunStatus(row[0])
                if status is not BrowserRunStatus.RUNNING:
                    raise RuntimeError("browser run is not running")
                if row[1]:
                    raise RuntimeError("run cancellation has been requested")
                if row[2] >= row[3]:
                    raise RuntimeError("browser run action budget exhausted")
                if (self._now() - row[4]).total_seconds() > row[5]:
                    raise RuntimeError("browser run duration budget exhausted")
                used = int(row[2]) + 1
                now = self._now()
                cursor.execute(
                    f"UPDATE {self.runs_table} SET actions_used = %s, updated_at = %s "
                    "WHERE tenant_id = %s AND run_id = %s",
                    (used, now, tenant_id, run_id),
                )
                self._append_event(
                    cursor, tenant_id, run_id, "run.action_budget_consumed",
                    {"actions_used": used, "max_actions": int(row[3])},
                )
        result = self.get_run(tenant_id, run_id)
        if result is None:
            raise RuntimeError("browser run disappeared after budget consumption")
        return result

    def request_cancel(self, tenant_id: str, run_id: str) -> BrowserRun:
        with self._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT status FROM {self.runs_table} "
                    "WHERE tenant_id = %s AND run_id = %s FOR UPDATE",
                    (tenant_id, run_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise KeyError("browser run not found")
                current = BrowserRunStatus(row[0])
                if current in _TERMINAL:
                    raise ValueError("terminal browser runs cannot be cancelled")
                now = self._now()
                target = (
                    BrowserRunStatus.CANCELLED
                    if current is BrowserRunStatus.QUEUED
                    else current
                )
                cursor.execute(
                    f"UPDATE {self.runs_table} SET status = %s, cancel_requested = TRUE, "
                    "updated_at = %s WHERE tenant_id = %s AND run_id = %s",
                    (target.value, now, tenant_id, run_id),
                )
                self._append_event(
                    cursor, tenant_id, run_id,
                    "run.cancelled" if target is BrowserRunStatus.CANCELLED else "run.cancel_requested",
                    {"status": target.value},
                )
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
        with self._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT e.run_id, e.tenant_id, e.sequence, e.event_type,
                           e.payload, e.created_at
                    FROM {self.events_table} e
                    JOIN {self.runs_table} r
                      ON r.run_id = e.run_id AND r.tenant_id = e.tenant_id
                    WHERE e.tenant_id = %s AND e.run_id = %s AND e.sequence > %s
                    ORDER BY e.sequence LIMIT %s
                    """,
                    (tenant_id, run_id, after_sequence, limit),
                )
                rows = cursor.fetchall()
        return tuple(self._event_from_row(row) for row in rows)
