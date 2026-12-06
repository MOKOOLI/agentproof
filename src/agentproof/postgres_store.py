"""PostgreSQL-backed approval storage for multi-host deployments.

Requires the optional psycopg 3 dependency. Each consume operation locks the
grant row in a transaction, so independent workers sharing PostgreSQL cannot
consume the same approval more than once.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from datetime import datetime
from typing import Any

from agentproof.approvals import ApprovalReceipt, _ApprovalRecord


class PostgresApprovalStore:
    """Durable approval store coordinated by PostgreSQL row-level locks.

    Pass a PostgreSQL DSN through application configuration. Use TLS and a
    least-privilege database role in production. Only token digests are stored.
    """

    def __init__(
        self,
        dsn: str,
        *,
        connect_timeout: int = 10,
        table_name: str = "agentproof_approvals",
    ) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn must be a non-empty PostgreSQL connection string")
        if (
            isinstance(connect_timeout, bool)
            or not isinstance(connect_timeout, int)
            or connect_timeout <= 0
        ):
            raise ValueError("connect_timeout must be a positive integer")
        if not table_name.isidentifier():
            raise ValueError("table_name must be a simple SQL identifier")

        try:
            import psycopg
        except ImportError as exc:
            raise ImportError(
                "PostgresApprovalStore requires psycopg; install agentproof[postgres]"
            ) from exc

        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self.table_name = table_name
        self._connect: Callable[..., Any] = psycopg.connect
        with self._connect(dsn, connect_timeout=connect_timeout) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self.table_name} (
                        token_digest CHAR(64) PRIMARY KEY,
                        action_digest CHAR(64) NOT NULL,
                        policy_version TEXT NOT NULL,
                        approved_by TEXT NOT NULL,
                        expires_at TIMESTAMPTZ NOT NULL,
                        consumed BOOLEAN NOT NULL DEFAULT FALSE
                    )
                    """
                )

    def put(self, token_digest: str, record: _ApprovalRecord) -> None:
        if record.expires_at.tzinfo is None or record.expires_at.utcoffset() is None:
            raise ValueError("approval expiry must be timezone-aware")
        with self._connect(
            self.dsn, connect_timeout=self.connect_timeout
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    INSERT INTO {self.table_name} (
                        token_digest, action_digest, policy_version,
                        approved_by, expires_at, consumed
                    ) VALUES (%s, %s, %s, %s, %s, FALSE)
                    """,
                    (
                        token_digest,
                        record.action_digest,
                        record.policy_version,
                        record.approved_by,
                        record.expires_at,
                    ),
                )

    def consume(
        self,
        token_digest: str,
        expected_action_digest: str,
        policy_version: str,
        now: datetime,
    ) -> ApprovalReceipt | None:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")

        with self._connect(
            self.dsn, connect_timeout=self.connect_timeout
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT action_digest, policy_version, approved_by,
                           expires_at, consumed
                    FROM {self.table_name}
                    WHERE token_digest = %s
                    FOR UPDATE
                    """,
                    (token_digest,),
                )
                row = cursor.fetchone()
                if row is None:
                    return None

                stored_digest, stored_version, approved_by, expires_at, consumed = row
                if consumed:
                    return None

                if now >= expires_at:
                    cursor.execute(
                        f"""
                        UPDATE {self.table_name}
                        SET consumed = TRUE
                        WHERE token_digest = %s AND consumed = FALSE
                        """,
                        (token_digest,),
                    )
                    return None

                if (
                    stored_digest.strip() != expected_action_digest
                    or stored_version != policy_version
                ):
                    return None

                cursor.execute(
                    f"""
                    UPDATE {self.table_name}
                    SET consumed = TRUE
                    WHERE token_digest = %s AND consumed = FALSE
                    """,
                    (token_digest,),
                )
                if cursor.rowcount != 1:
                    return None

                return ApprovalReceipt(
                    action_digest=stored_digest.strip(),
                    policy_version=stored_version,
                    approved_by=approved_by,
                    consumed_at=now,
                    expires_at=expires_at,
                )
