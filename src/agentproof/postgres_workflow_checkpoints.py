"""Tenant-scoped immutable PostgreSQL workflow checkpoints.

Checkpoint state is a compact recovery cursor, not a browser session dump.
Never persist credentials, cookies, raw page bodies, or untrusted instructions.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from agentproof.postgres_browser_runs import PostgresBrowserRunStore

MAX_CHECKPOINT_BYTES = 65_536
MAX_CHECKPOINT_DEPTH = 64
_CHECKPOINT_KEY = re.compile(r"^[a-z][a-z0-9_.-]{0,95}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")


class CheckpointConflict(RuntimeError):
    """The caller's expected checkpoint sequence is stale."""


class CheckpointIdempotencyConflict(RuntimeError):
    """An idempotency key was reused for different checkpoint content."""


@dataclass(frozen=True, slots=True)
class WorkflowCheckpoint:
    tenant_id: str
    run_id: str
    sequence: int
    checkpoint_key: str
    state: dict[str, Any]
    state_digest: str
    idempotency_key: str
    created_at: str


def _validate_json_value(value: Any, *, depth: int = 0, active: set[int] | None = None) -> None:
    """Accept only unambiguous JSON values with string object keys and bounded depth."""
    if depth > MAX_CHECKPOINT_DEPTH:
        raise ValueError("checkpoint state exceeds maximum JSON nesting depth")
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("checkpoint state cannot contain non-finite numbers")
        return
    if active is None:
        active = set()
    if isinstance(value, Mapping):
        identity = id(value)
        if identity in active:
            raise ValueError("checkpoint state cannot contain circular references")
        active.add(identity)
        try:
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError("checkpoint object keys must be strings")
                _validate_json_value(item, depth=depth + 1, active=active)
        finally:
            active.remove(identity)
        return
    if isinstance(value, list):
        identity = id(value)
        if identity in active:
            raise ValueError("checkpoint state cannot contain circular references")
        active.add(identity)
        try:
            for item in value:
                _validate_json_value(item, depth=depth + 1, active=active)
        finally:
            active.remove(identity)
        return
    raise ValueError("checkpoint state must contain only strict JSON values")


class PostgresWorkflowCheckpointStore:
    """Append-only, tenant-scoped checkpoints with CAS and idempotent writes."""

    def __init__(
        self,
        run_store: PostgresBrowserRunStore,
        *,
        table_name: str = "agentproof_workflow_checkpoints",
    ) -> None:
        if not isinstance(run_store, PostgresBrowserRunStore):
            raise TypeError("run_store must be a PostgresBrowserRunStore")
        if not isinstance(table_name, str) or not re.fullmatch(
            r"agentproof_[a-z0-9_]{1,40}", table_name
        ):
            raise ValueError("table_name must be a safe agentproof_ SQL identifier")
        self.run_store = run_store
        self.table_name = table_name

    @staticmethod
    def _text(name: str, value: str, *, maximum: int = 200) -> None:
        if not isinstance(value, str) or not value.strip() or len(value) > maximum:
            raise ValueError(f"{name} must be a non-empty string of at most {maximum} characters")

    @staticmethod
    def _state(state: Mapping[str, Any]) -> tuple[str, str]:
        if not isinstance(state, Mapping):
            raise ValueError("checkpoint state must be a mapping")
        _validate_json_value(state)
        try:
            encoded = json.dumps(
                dict(state),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            payload = encoded.encode("utf-8")
        except (TypeError, ValueError, RecursionError, UnicodeEncodeError) as exc:
            raise ValueError("checkpoint state must contain valid strict JSON values") from exc
        if len(payload) > MAX_CHECKPOINT_BYTES:
            raise ValueError("checkpoint state exceeds 64 KiB")
        return encoded, hashlib.sha256(payload).hexdigest()

    @staticmethod
    def _from_row(row: tuple[Any, ...]) -> WorkflowCheckpoint:
        if len(row) != 8:
            raise ValueError("stored workflow checkpoint row has an invalid shape")
        tenant_id, run_id, sequence, checkpoint_key, state, digest, idem, created_at = row
        if not isinstance(tenant_id, str) or not isinstance(run_id, str):
            raise ValueError("stored workflow checkpoint identity is invalid")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise ValueError("stored workflow checkpoint sequence is invalid")
        if not isinstance(checkpoint_key, str) or not isinstance(idem, str):
            raise ValueError("stored workflow checkpoint keys are invalid")
        if not isinstance(state, dict):
            raise ValueError("stored workflow checkpoint state is invalid")
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest.strip()):
            raise ValueError("stored workflow checkpoint digest is malformed")
        if not isinstance(created_at, datetime):
            raise ValueError("stored workflow checkpoint timestamp is invalid")
        canonical, actual_digest = PostgresWorkflowCheckpointStore._state(state)
        if actual_digest != digest.strip():
            raise ValueError("stored workflow checkpoint digest verification failed")
        return WorkflowCheckpoint(
            tenant_id=tenant_id,
            run_id=run_id,
            sequence=sequence,
            checkpoint_key=checkpoint_key,
            state=json.loads(canonical),
            state_digest=digest.strip(),
            idempotency_key=idem,
            created_at=created_at.isoformat(),
        )

    @staticmethod
    def _select(table_name: str) -> str:
        return f"""
            SELECT tenant_id, run_id, sequence, checkpoint_key, state,
                   state_digest, idempotency_key, created_at
            FROM {table_name}
        """

    def save(
        self,
        tenant_id: str,
        run_id: str,
        checkpoint_key: str,
        state: Mapping[str, Any],
        *,
        expected_sequence: int,
        idempotency_key: str,
    ) -> WorkflowCheckpoint:
        """Append one checkpoint iff the expected latest sequence still matches."""
        self._text("tenant_id", tenant_id)
        self._text("run_id", run_id)
        self._text("checkpoint_key", checkpoint_key, maximum=96)
        self._text("idempotency_key", idempotency_key, maximum=200)
        if not _CHECKPOINT_KEY.fullmatch(checkpoint_key):
            raise ValueError("checkpoint_key must be a lowercase checkpoint identifier")
        if (
            isinstance(expected_sequence, bool)
            or not isinstance(expected_sequence, int)
            or not 0 <= expected_sequence < 2**63 - 1
        ):
            raise ValueError("expected_sequence must be a non-negative 64-bit integer")
        encoded, digest = self._state(state)
        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT run_id FROM {self.run_store.runs_table} "
                    "WHERE tenant_id = %s AND run_id = %s FOR UPDATE",
                    (tenant_id, run_id),
                )
                if cursor.fetchone() is None:
                    raise KeyError("browser run not found")
                cursor.execute(
                    self._select(self.table_name)
                    + " WHERE tenant_id = %s AND run_id = %s AND idempotency_key = %s",
                    (tenant_id, run_id, idempotency_key),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    saved = self._from_row(existing)
                    if saved.state_digest != digest or saved.checkpoint_key != checkpoint_key:
                        raise CheckpointIdempotencyConflict(
                            "idempotency key already belongs to different checkpoint content"
                        )
                    return saved
                cursor.execute(
                    f"SELECT COALESCE(MAX(sequence), 0) FROM {self.table_name} "
                    "WHERE tenant_id = %s AND run_id = %s",
                    (tenant_id, run_id),
                )
                latest = int(cursor.fetchone()[0])
                if latest != expected_sequence:
                    raise CheckpointConflict(
                        f"checkpoint sequence changed: expected {expected_sequence}, found {latest}"
                    )
                cursor.execute(
                    f"""
                    INSERT INTO {self.table_name} (
                        tenant_id, run_id, sequence, checkpoint_key, state,
                        state_digest, idempotency_key
                    ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s)
                    RETURNING tenant_id, run_id, sequence, checkpoint_key, state,
                              state_digest, idempotency_key, created_at
                    """,
                    (
                        tenant_id, run_id, latest + 1, checkpoint_key,
                        encoded, digest, idempotency_key,
                    ),
                )
                row = cursor.fetchone()
        if row is None:
            raise RuntimeError("workflow checkpoint insert returned no row")
        return self._from_row(row)

    def latest(self, tenant_id: str, run_id: str) -> WorkflowCheckpoint | None:
        self._text("tenant_id", tenant_id)
        self._text("run_id", run_id)
        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    self._select(self.table_name)
                    + " WHERE tenant_id = %s AND run_id = %s ORDER BY sequence DESC LIMIT 1",
                    (tenant_id, run_id),
                )
                row = cursor.fetchone()
        return self._from_row(row) if row is not None else None

    def list_after(
        self, tenant_id: str, run_id: str, *, after_sequence: int = 0, limit: int = 100
    ) -> tuple[WorkflowCheckpoint, ...]:
        self._text("tenant_id", tenant_id)
        self._text("run_id", run_id)
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer between 1 and 500")
        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    self._select(self.table_name)
                    + " WHERE tenant_id = %s AND run_id = %s AND sequence > %s "
                    "ORDER BY sequence LIMIT %s",
                    (tenant_id, run_id, after_sequence, limit),
                )
                rows = cursor.fetchall()
        return tuple(self._from_row(row) for row in rows)
