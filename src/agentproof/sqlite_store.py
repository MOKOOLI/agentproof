"""Durable SQLite-backed approval storage with atomic token consumption.

SQLite is intended for a single host or shared local volume. It is not a
distributed database and should not be placed on an unreliable network share.
"""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from agentproof.approvals import ApprovalReceipt, ApprovalStore, _ApprovalRecord


class SQLiteApprovalStore:
    """Persist approval token digests and consume each grant exactly once.

    Every operation opens and closes its own connection. BEGIN IMMEDIATE
    serializes competing consumers across threads and processes that share
    this database. The database stores token digests, never raw bearer tokens.
    """

    def __init__(self, database: str | Path, *, timeout_seconds: float = 10.0) -> None:
        self.database = str(database)
        if self.database == ":memory:":
            raise ValueError("SQLiteApprovalStore requires a file-backed database")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a finite number greater than zero")
        self.timeout_seconds = timeout_seconds
        with closing(self._connect()) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS agentproof_approvals (
                    token_digest TEXT PRIMARY KEY,
                    action_digest TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    approved_by TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    consumed INTEGER NOT NULL DEFAULT 0
                        CHECK (consumed IN (0, 1))
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database,
            timeout=self.timeout_seconds,
            isolation_level=None,
        )
        connection.execute(
            f"PRAGMA busy_timeout = {int(self.timeout_seconds * 1000)}"
        )
        return connection

    def put(self, token_digest: str, record: _ApprovalRecord) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO agentproof_approvals (
                    token_digest, action_digest, policy_version,
                    approved_by, expires_at, consumed
                ) VALUES (?, ?, ?, ?, ?, 0)
                """,
                (
                    token_digest,
                    record.action_digest,
                    record.policy_version,
                    record.approved_by,
                    record.expires_at.isoformat(),
                ),
            )

    def consume(
        self,
        token_digest: str,
        expected_action_digest: str,
        policy_version: str,
        now: datetime,
    ) -> ApprovalReceipt | None:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    """
                    SELECT action_digest, policy_version, approved_by,
                           expires_at, consumed
                    FROM agentproof_approvals
                    WHERE token_digest = ?
                    """,
                    (token_digest,),
                ).fetchone()

                if row is None or row[4]:
                    connection.execute("COMMIT")
                    return None

                stored_digest, stored_version, approved_by, expires_at, _ = row
                expiry = datetime.fromisoformat(expires_at)

                if now >= expiry:
                    connection.execute(
                        """
                        UPDATE agentproof_approvals
                        SET consumed = 1
                        WHERE token_digest = ? AND consumed = 0
                        """,
                        (token_digest,),
                    )
                    connection.execute("COMMIT")
                    return None

                if (
                    stored_digest != expected_action_digest
                    or stored_version != policy_version
                ):
                    connection.execute("COMMIT")
                    return None

                updated = connection.execute(
                    """
                    UPDATE agentproof_approvals
                    SET consumed = 1
                    WHERE token_digest = ? AND consumed = 0
                    """,
                    (token_digest,),
                )
                if updated.rowcount != 1:
                    connection.execute("COMMIT")
                    return None

                connection.execute("COMMIT")
                return ApprovalReceipt(
                    action_digest=stored_digest,
                    policy_version=stored_version,
                    approved_by=approved_by,
                    consumed_at=now,
                    expires_at=expiry,
                )
            except Exception:
                connection.execute("ROLLBACK")
                raise
