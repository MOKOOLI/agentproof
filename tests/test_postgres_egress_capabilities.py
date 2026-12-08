from contextlib import contextmanager
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from agentproof.egress_policy import EgressPolicyError, EgressTarget, GatewayCapability
from agentproof.postgres_browser_runs import PostgresBrowserRunStore
from agentproof.postgres_egress_capabilities import PostgresEgressCapabilityStore


class FakeCursor:
    def __init__(self, store: "FakeRunStore") -> None:
        self.store = store

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, query: str, params: tuple[object, ...]) -> None:
        self.store.query = query
        self.store.params = params

    def fetchone(self) -> tuple[str] | None:
        return ("nonce",) if self.store.insert_succeeds else None


class FakeConnection:
    def __init__(self, store: "FakeRunStore") -> None:
        self.store = store

    def cursor(self) -> FakeCursor:
        return FakeCursor(self.store)


class FakeRunStore(PostgresBrowserRunStore):
    def __init__(self, *, insert_succeeds: bool = True) -> None:
        self.insert_succeeds = insert_succeeds
        self.query = ""
        self.params: tuple[object, ...] = ()
        self.connection_count = 0

    @contextmanager
    def _tenant_connection(self, tenant_id: str) -> Iterator[FakeConnection]:
        assert tenant_id == "tenant-a"
        self.connection_count += 1
        yield FakeConnection(self)


def make_capability() -> GatewayCapability:
    target = EgressTarget.from_resolution(
        "www.example.com",
        ["8.8.8.8"],
        allowed_hosts=["www.example.com"],
    )
    return GatewayCapability.issue(
        signing_key=b"x" * 32,
        tenant_id="tenant-a",
        run_id="run-1",
        policy_revision="policy-7",
        target=target,
        now=datetime(2026, 12, 8, 9, 0, tzinfo=UTC),
    )


def test_postgres_store_consumes_capability_with_atomic_insert() -> None:
    run_store = FakeRunStore()
    store = PostgresEgressCapabilityStore(run_store)
    capability = make_capability()
    store.consume(
        capability,
        signing_key=b"x" * 32,
        tenant_id="tenant-a",
        run_id="run-1",
        policy_revision="policy-7",
        now=datetime(2026, 12, 8, 9, 0, tzinfo=UTC),
    )
    assert run_store.connection_count == 1
    assert "ON CONFLICT (tenant_id, run_id, nonce) DO NOTHING" in run_store.query
    assert "RETURNING nonce" in run_store.query
    assert run_store.params[:3] == ("tenant-a", "run-1", capability.nonce)


def test_postgres_store_rejects_replayed_capability() -> None:
    run_store = FakeRunStore(insert_succeeds=False)
    store = PostgresEgressCapabilityStore(run_store)
    with pytest.raises(EgressPolicyError, match="already been consumed"):
        store.consume(
            make_capability(),
            signing_key=b"x" * 32,
            tenant_id="tenant-a",
            run_id="run-1",
            policy_revision="policy-7",
            now=datetime(2026, 12, 8, 9, 0, tzinfo=UTC),
        )


def test_postgres_store_verifies_before_opening_database_connection() -> None:
    run_store = FakeRunStore()
    store = PostgresEgressCapabilityStore(run_store)
    with pytest.raises(EgressPolicyError, match="identity"):
        store.consume(
            make_capability(),
            signing_key=b"x" * 32,
            tenant_id="tenant-b",
            run_id="run-1",
            policy_revision="policy-7",
            now=datetime(2026, 12, 8, 9, 0, tzinfo=UTC),
        )
    assert run_store.connection_count == 0


def test_postgres_store_rejects_unsafe_table_identifier() -> None:
    run_store = FakeRunStore()
    with pytest.raises(ValueError, match="safe"):
        PostgresEgressCapabilityStore(run_store, table_name="nonce; DROP TABLE users")
