"""Durable, tenant-scoped, one-time consumption of browser egress capabilities.

This is a control-plane primitive, not a network proxy. A gateway adapter must
call consume() immediately before connecting and must pin the exact addresses
inside the verified capability for the lifetime of that connection.
"""
from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import Any

from agentproof.egress_policy import EgressPolicyError, GatewayCapability
from agentproof.postgres_browser_runs import PostgresBrowserRunStore


class PostgresEgressCapabilityStore:
    """Atomically consume signed egress nonces in PostgreSQL."""

    def __init__(
        self,
        run_store: PostgresBrowserRunStore,
        *,
        table_name: str = "agentproof_egress_capability_nonces",
    ) -> None:
        if not isinstance(run_store, PostgresBrowserRunStore):
            raise TypeError("run_store must be a PostgresBrowserRunStore")
        if not isinstance(table_name, str) or not re.fullmatch(
            r"agentproof_[a-z0-9_]{1,40}", table_name
        ):
            raise ValueError("table_name must be a safe agentproof_ SQL identifier")
        self.run_store = run_store
        self.table_name = table_name

    def consume(
        self,
        capability: GatewayCapability,
        *,
        signing_key: bytes,
        tenant_id: str,
        run_id: str,
        policy_revision: str,
        now: datetime | None = None,
    ) -> None:
        """Verify and durably consume a capability exactly once.

        Concurrent consumers race on the primary key; only one INSERT can
        return a row. The transaction must commit before the caller opens a
        network connection. A failed or rolled-back transaction authorizes
        no network side effect.
        """
        if not isinstance(capability, GatewayCapability):
            raise TypeError("capability must be a GatewayCapability")
        capability.verify(
            signing_key=signing_key,
            tenant_id=tenant_id,
            run_id=run_id,
            policy_revision=policy_revision,
            now=now,
        )
        consumed_at = now or datetime.now(UTC)
        fingerprint = hashlib.sha256(capability.signature.encode("ascii")).hexdigest()
        with self.run_store._tenant_connection(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    INSERT INTO {self.table_name}
                        (tenant_id, run_id, nonce, capability_fingerprint,
                         hostname, expires_at, consumed_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, run_id, nonce) DO NOTHING
                    RETURNING nonce
                    """,
                    (
                        tenant_id,
                        run_id,
                        capability.nonce,
                        fingerprint,
                        capability.hostname,
                        capability.expires_at.astimezone(UTC),
                        consumed_at.astimezone(UTC),
                    ),
                )
                if cursor.fetchone() is None:
                    raise EgressPolicyError("capability nonce has already been consumed")
