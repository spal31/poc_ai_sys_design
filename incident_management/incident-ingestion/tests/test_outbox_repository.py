"""PostgresOutboxRepository.

The unit tests use a fake DB-API connection and check transaction handling and
row mapping. The integration tests check the SQL itself against a real
PostgreSQL. They are skipped unless ``OUTBOX_TEST_POSTGRES=1`` (and the
``POSTGRES_*`` env vars point at a database), so the default suite needs no
containers. Each run uses a throwaway table.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from core.config import PostgresSettings
from messaging.events import EventEnvelope, PublishReceipt
from repositories.outbox_repository import (
    PostgresOutboxRepository,
    add_outbox_event,
    schema_ddl,
)

OCCURRED_AT = datetime(2026, 12, 8, 10, 30, tzinfo=UTC)


def envelope(n: int, signal_id: str = "sig-a") -> EventEnvelope:
    return EventEnvelope(event_id=UUID(int=n), event_type="signal.received", signal_id=signal_id,
                         occurred_at=OCCURRED_AT, payload={"n": n, "b": 1, "a": 2})


# -- unit tests with a fake connection --------------------------------------------


class FakeCursor:
    def __init__(self, conn: FakeConnection) -> None:
        self.conn, self.rowcount = conn, 1

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        self.conn.executed.append((" ".join(sql.split()), tuple(params)))
        if self.conn.fail_next:
            error, self.conn.fail_next = self.conn.fail_next, None
            raise error

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.conn.rows

    def close(self) -> None:
        pass


class FakeConnection:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.commits = self.rollbacks = 0
        self.closed = False
        self.fail_next: Exception | None = None
        self.rows: list[tuple[Any, ...]] = []

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def conns() -> list[FakeConnection]:
    return []


@pytest.fixture
def repo(conns: list[FakeConnection]) -> PostgresOutboxRepository:
    def connect() -> FakeConnection:
        conns.append(FakeConnection())
        return conns[-1]

    return PostgresOutboxRepository(connect=connect)


def test_add_outbox_event_uses_callers_cursor_and_is_idempotent_on_event_id() -> None:
    conn = FakeConnection()
    cursor = conn.cursor()
    assert add_outbox_event(cursor, envelope(1)) is True
    [(sql, params)] = conn.executed
    assert "ON CONFLICT (event_id) DO NOTHING" in sql
    assert params[0] == str(UUID(int=1)) and params[2] == "sig-a"
    assert json.loads(params[5]) == {"a": 2, "b": 1, "n": 1}
    assert conn.commits == 0  # the caller owns the transaction

    cursor.rowcount = 0
    assert add_outbox_event(cursor, envelope(1)) is False


def test_each_call_commits_and_reuses_one_connection(repo: PostgresOutboxRepository,
                                                     conns: list[FakeConnection]) -> None:
    repo.mark_published(UUID(int=1), PublishReceipt("t", 0, 5))
    repo.schedule_retry(UUID(int=1), "w", 1, 2.0, "err")
    assert len(conns) == 1 and conns[0].commits == 2


def test_error_rolls_back_discards_connection_and_reconnects(repo: PostgresOutboxRepository,
                                                             conns: list[FakeConnection]) -> None:
    repo.create_schema()
    conns[0].fail_next = ConnectionError("server closed the connection")
    with pytest.raises(ConnectionError):
        repo.mark_failed(UUID(int=1), "w", 3, "err")
    assert conns[0].rollbacks == 1 and conns[0].closed

    repo.release([UUID(int=1)], "w")
    assert len(conns) == 2 and conns[1].commits == 1


def test_claim_maps_rows_to_records_sorted_by_sequence(repo: PostgresOutboxRepository,
                                                       conns: list[FakeConnection]) -> None:
    repo.create_schema()
    conns[0].rows = [
        (7, str(UUID(int=2)), "signal.received", "sig-b", 1, OCCURRED_AT, '{"x": 1}', 2),
        (3, UUID(int=1), "signal.received", "sig-a", 1, OCCURRED_AT, {"y": 2}, 0),
    ]
    records = repo.claim_batch("w", 10, 60)
    assert [r.sequence for r in records] == [3, 7]
    assert records[1].envelope.event_id == UUID(int=2)
    assert records[1].envelope.payload == {"x": 1} and records[1].attempts == 2
    sql = [s for s, _ in conns[0].executed]
    assert sql[-2].startswith("SELECT pg_advisory_xact_lock")
    assert "FOR UPDATE SKIP LOCKED" in sql[-1]
    assert conns[0].executed[-1][1] == (10, "w", 60.0)


def test_release_of_nothing_skips_the_database(repo: PostgresOutboxRepository,
                                               conns: list[FakeConnection]) -> None:
    assert repo.release([], "w") == 0
    assert conns == []


@pytest.mark.parametrize("table", ["Outbox", "outbox; drop table x", "1abc", ""])
def test_table_name_is_validated(table: str) -> None:
    with pytest.raises(ValueError):
        schema_ddl(table)
    with pytest.raises(ValueError):
        PostgresOutboxRepository(connect=FakeConnection, table=table)


def test_postgres_password_is_not_in_repr() -> None:
    assert "s3cret" not in repr(PostgresSettings(password="s3cret"))


# -- integration tests against a real PostgreSQL ---------------------------------

pg = pytest.mark.skipif(os.environ.get("OUTBOX_TEST_POSTGRES") != "1",
                        reason="set OUTBOX_TEST_POSTGRES=1 to run against PostgreSQL")


@pytest.fixture
def pg_repo() -> Iterator[tuple[PostgresOutboxRepository, Any, str]]:
    import pg8000.dbapi

    settings = PostgresSettings.from_env()
    table = f"outbox_test_{uuid.uuid4().hex[:12]}"

    def connect() -> Any:
        return pg8000.dbapi.connect(host=settings.host, port=settings.port, user=settings.user,
                                    password=settings.password, database=settings.database)

    repo = PostgresOutboxRepository(connect=connect, table=table)
    repo.create_schema()
    admin = connect()
    admin.autocommit = True
    try:
        yield repo, admin, table
    finally:
        repo.close()
        admin.cursor().execute(f"DROP TABLE IF EXISTS {table}")
        admin.close()


def _insert(admin: Any, table: str, *envelopes: EventEnvelope) -> list[bool]:
    cur = admin.cursor()
    return [add_outbox_event(cur, e, table=table) for e in envelopes]


def _ids(records: Sequence[Any]) -> list[int]:
    return [r.event_id.int for r in records]


@pg
def test_pg_enqueue_is_idempotent_and_payload_round_trips(pg_repo: Any) -> None:
    repo, admin, table = pg_repo
    assert _insert(admin, table, envelope(1), envelope(1)) == [True, False]
    [record] = repo.claim_batch("w1", 10, 60)
    assert record.envelope == envelope(1) and record.attempts == 0


@pg
def test_pg_lease_excludes_claimed_rows_until_settled(pg_repo: Any) -> None:
    repo, admin, table = pg_repo
    _insert(admin, table, envelope(1, "a"), envelope(2, "b"))
    assert _ids(repo.claim_batch("w1", 10, 60)) == [1, 2]
    assert repo.claim_batch("w2", 10, 60) == []

    assert repo.mark_published(UUID(int=1), PublishReceipt("t", 1, 9)) is True
    assert repo.mark_published(UUID(int=1), PublishReceipt("t", 1, 9)) is False  # idempotent
    assert repo.release([UUID(int=2)], "w2") == 0  # not w2's lease
    assert repo.release([UUID(int=2)], "w1") == 1
    assert _ids(repo.claim_batch("w2", 10, 60)) == [2]


@pg
def test_pg_backoff_blocks_later_events_of_the_same_signal(pg_repo: Any) -> None:
    repo, admin, table = pg_repo
    _insert(admin, table, envelope(1, "a"), envelope(2, "b"), envelope(3, "a"))
    repo.claim_batch("w1", 10, 60)
    assert repo.schedule_retry(UUID(int=1), "w1", 1, 3600, "down") is True
    repo.release([UUID(int=2), UUID(int=3)], "w1")

    assert _ids(repo.claim_batch("w1", 10, 60)) == [2]  # 3 waits behind 1


@pg
def test_pg_lease_on_head_event_blocks_its_signal_for_other_workers(pg_repo: Any) -> None:
    repo, admin, table = pg_repo
    _insert(admin, table, envelope(1, "a"))
    assert _ids(repo.claim_batch("w1", 10, 60)) == [1]
    _insert(admin, table, envelope(2, "a"), envelope(3, "b"))
    assert _ids(repo.claim_batch("w2", 10, 60)) == [3]


@pg
def test_pg_failed_event_unblocks_its_signal_and_expired_lease_is_reclaimable(pg_repo: Any) -> None:
    repo, admin, table = pg_repo
    _insert(admin, table, envelope(1, "a"), envelope(2, "a"))
    repo.claim_batch("w1", 1, 60)
    assert repo.mark_failed(UUID(int=1), "w1", 1, "too large") is True
    assert repo.mark_failed(UUID(int=1), "w1", 1, "too large") is False

    assert _ids(repo.claim_batch("w1", 10, 0.001)) == [2]
    admin.cursor().execute("SELECT pg_sleep(0.05)")
    assert _ids(repo.claim_batch("w2", 10, 60)) == [2]  # w1's lease expired
    assert repo.schedule_retry(UUID(int=2), "w1", 1, 1, "late") is False  # w1 lost the lease
