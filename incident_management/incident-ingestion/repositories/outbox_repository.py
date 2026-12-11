"""PostgreSQL storage for the transactional outbox.

Two sides:

- **Write side, used by domain code:** ``add_outbox_event(cursor, envelope)`` inserts
  through the *caller's* cursor, so the event commits or rolls back together with
  the state change it describes. It is idempotent on ``event_id``.
- **Relay side, used by ``messaging.outbox_publisher``:** ``PostgresOutboxRepository``
  claims, settles and releases rows. Each method runs in its own short transaction.

The SQL is plain DB-API 2.0 with ``%s`` placeholders. The default driver is
``pg8000`` (pure Python, so it needs no libpq DLL), but any ``format``-paramstyle
driver works through ``connect``.

Row lifecycle::

    pending ──ack──► published
       │ ▲
       │ └─ transient failure: attempts+1, next_attempt_at = now + backoff
       └──── permanent failure / max_attempts ──► failed  (dead letter)

A row is "leased" while ``locked_until > now()``. A lease that expires (worker
crash) makes the row claimable again. To replay dead letters, set
``status = 'pending', attempts = 0, next_attempt_at = now()``.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from core.config import PostgresSettings
from messaging.events import EventEnvelope, OutboxRecord, PublishReceipt

logger = logging.getLogger(__name__)

DEFAULT_TABLE = "outbox_events"
_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


class Cursor(Protocol):
    rowcount: int

    def execute(self, operation: str, parameters: Sequence[Any] = ...) -> Any: ...

    def fetchall(self) -> Sequence[Sequence[Any]]: ...

    def close(self) -> None: ...


class Connection(Protocol):
    def cursor(self) -> Cursor: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


def _check_table(table: str) -> str:
    if not _IDENTIFIER.match(table):
        raise ValueError(f"invalid table name {table!r}")
    return table


def schema_ddl(table: str = DEFAULT_TABLE) -> list[str]:
    t = _check_table(table)
    return [
        f"""
        CREATE TABLE IF NOT EXISTS {t} (
            id              BIGSERIAL PRIMARY KEY,
            event_id        UUID        NOT NULL UNIQUE,
            event_type      TEXT        NOT NULL CHECK (event_type <> ''),
            signal_id       TEXT        NOT NULL CHECK (signal_id <> ''),
            schema_version  INTEGER     NOT NULL,
            occurred_at     TIMESTAMPTZ NOT NULL,
            payload         JSONB       NOT NULL,
            status          TEXT        NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'published', 'failed')),
            attempts        INTEGER     NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            locked_by       TEXT,
            locked_until    TIMESTAMPTZ,
            last_error      TEXT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            published_at    TIMESTAMPTZ,
            failed_at       TIMESTAMPTZ,
            kafka_topic     TEXT,
            kafka_partition INTEGER,
            kafka_offset    BIGINT
        )
        """,
        f"CREATE INDEX IF NOT EXISTS {t}_pending_idx ON {t} (id) WHERE status = 'pending'",
        f"CREATE INDEX IF NOT EXISTS {t}_pending_signal_idx "
        f"ON {t} (signal_id, id) WHERE status = 'pending'",
    ]


def add_outbox_event(cursor: Cursor, envelope: EventEnvelope, table: str = DEFAULT_TABLE) -> bool:
    """Insert an event using the caller's transaction. Returns False if ``event_id`` already exists.

    Re-running a domain transaction with the same ``event_id`` is a no-op, so the
    first-written content wins. Don't commit here: the caller owns the transaction.
    """
    cursor.execute(
        f"""
        INSERT INTO {_check_table(table)}
            (event_id, event_type, signal_id, schema_version, occurred_at, payload)
        VALUES (%s::uuid, %s, %s, %s, %s, %s::jsonb)
        ON CONFLICT (event_id) DO NOTHING
        """,
        (
            str(envelope.event_id),
            envelope.event_type,
            envelope.signal_id,
            envelope.schema_version,
            envelope.occurred_at,
            json.dumps(dict(envelope.payload), sort_keys=True, allow_nan=False),
        ),
    )
    return cursor.rowcount == 1


def _default_connect(settings: PostgresSettings) -> Callable[[], Connection]:
    def connect() -> Connection:
        import pg8000.dbapi  # imported lazily so the module loads without a driver installed

        return pg8000.dbapi.connect(
            host=settings.host,
            port=settings.port,
            user=settings.user,
            password=settings.password,
            database=settings.database,
            timeout=settings.connect_timeout_seconds,
        )

    return connect


def _as_uuid(value: Any) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _as_json(value: Any) -> dict[str, Any]:
    return json.loads(value) if isinstance(value, (str, bytes)) else value


class PostgresOutboxRepository:
    """Relay-side outbox access. Implements ``messaging.outbox_publisher.OutboxRepository``.

    Keeps one connection and reconnects after any error. Thread-safe: calls are
    serialized on the connection.
    """

    def __init__(
        self,
        settings: PostgresSettings | None = None,
        *,
        connect: Callable[[], Connection] | None = None,
        table: str = DEFAULT_TABLE,
    ) -> None:
        if connect is None:
            if settings is None:
                raise ValueError("pass settings or connect")
            connect = _default_connect(settings)
        self._connect = connect
        self._table = _check_table(table)
        self._conn: Connection | None = None
        self._lock = threading.Lock()

    @contextmanager
    def _transaction(self) -> Iterator[Cursor]:
        with self._lock:
            if self._conn is None:
                self._conn = self._connect()
            conn = self._conn
            cursor = conn.cursor()
            try:
                yield cursor
                conn.commit()
            except BaseException:
                self._discard(conn)
                raise
            finally:
                try:
                    cursor.close()
                except Exception:  # noqa: BLE001 - the connection may already be gone
                    pass

    def _discard(self, conn: Connection) -> None:
        # Drop the connection on any error. A fresh one is cheaper than working
        # out whether this one is still usable.
        self._conn = None
        for action in (conn.rollback, conn.close):
            try:
                action()
            except Exception:  # noqa: BLE001
                pass

    def create_schema(self) -> None:
        with self._transaction() as cur:
            for statement in schema_ddl(self._table):
                cur.execute(statement)

    def claim_batch(self, worker_id: str, limit: int, lease_seconds: float) -> list[OutboxRecord]:
        """Lease up to ``limit`` due, pending rows in insertion order.

        A row is claimable only if no earlier pending row for the same ``signal_id``
        is still backing off or leased by someone else. So one signal's events are
        never in flight on two workers at once, and never overtake each other.

        The transaction-scoped advisory lock serializes claims across workers. Under
        READ COMMITTED, each statement after the lock sees leases committed by the
        previous claimer. Without the lock, two concurrent claims could both judge
        the same head-of-line row unleased.
        """
        t = self._table
        with self._transaction() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"outbox_claim:{t}",))
            cur.execute(
                f"""
                WITH eligible AS (
                    SELECT o.id
                    FROM {t} o
                    WHERE o.status = 'pending'
                      AND o.next_attempt_at <= now()
                      AND (o.locked_until IS NULL OR o.locked_until <= now())
                      AND NOT EXISTS (
                          SELECT 1 FROM {t} p
                          WHERE p.signal_id = o.signal_id
                            AND p.status = 'pending'
                            AND p.id < o.id
                            AND (p.next_attempt_at > now() OR p.locked_until > now())
                      )
                    ORDER BY o.id
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE {t} o
                SET locked_by = %s,
                    locked_until = now() + make_interval(secs => %s)
                FROM eligible
                WHERE o.id = eligible.id
                RETURNING o.id, o.event_id, o.event_type, o.signal_id, o.schema_version,
                          o.occurred_at, o.payload, o.attempts
                """,
                (limit, worker_id, float(lease_seconds)),
            )
            rows = cur.fetchall()
        records = [
            OutboxRecord(
                sequence=int(row[0]),
                envelope=EventEnvelope(
                    event_id=_as_uuid(row[1]),
                    event_type=row[2],
                    signal_id=row[3],
                    schema_version=int(row[4]),
                    occurred_at=row[5] if isinstance(row[5], datetime) else datetime.fromisoformat(row[5]),
                    payload=_as_json(row[6]),
                ),
                attempts=int(row[7]),
            )
            for row in rows
        ]
        records.sort(key=lambda r: r.sequence)  # RETURNING order is unspecified
        return records

    def mark_published(self, event_id: UUID, receipt: PublishReceipt) -> bool:
        with self._transaction() as cur:
            cur.execute(
                f"""
                UPDATE {self._table}
                SET status = 'published', published_at = now(),
                    locked_by = NULL, locked_until = NULL, last_error = NULL,
                    kafka_topic = %s, kafka_partition = %s, kafka_offset = %s
                WHERE event_id = %s::uuid AND status = 'pending'
                """,
                (receipt.topic, receipt.partition, receipt.offset, str(event_id)),
            )
            return cur.rowcount == 1

    def schedule_retry(
        self, event_id: UUID, worker_id: str, attempts: int, delay_seconds: float, error: str
    ) -> bool:
        with self._transaction() as cur:
            cur.execute(
                f"""
                UPDATE {self._table}
                SET attempts = %s,
                    next_attempt_at = now() + make_interval(secs => %s),
                    last_error = %s, locked_by = NULL, locked_until = NULL
                WHERE event_id = %s::uuid AND status = 'pending' AND locked_by = %s
                """,
                (attempts, float(delay_seconds), error, str(event_id), worker_id),
            )
            return cur.rowcount == 1

    def mark_failed(self, event_id: UUID, worker_id: str, attempts: int, error: str) -> bool:
        with self._transaction() as cur:
            cur.execute(
                f"""
                UPDATE {self._table}
                SET status = 'failed', failed_at = now(), attempts = %s,
                    last_error = %s, locked_by = NULL, locked_until = NULL
                WHERE event_id = %s::uuid AND status = 'pending' AND locked_by = %s
                """,
                (attempts, error, str(event_id), worker_id),
            )
            return cur.rowcount == 1

    def release(self, event_ids: Sequence[UUID], worker_id: str) -> int:
        """End this worker's lease on rows it didn't attempt. Attempts are unchanged."""
        if not event_ids:
            return 0
        with self._transaction() as cur:
            cur.execute(
                f"""
                UPDATE {self._table}
                SET locked_by = NULL, locked_until = NULL
                WHERE event_id = ANY(%s::uuid[]) AND status = 'pending' AND locked_by = %s
                """,
                ([str(e) for e in event_ids], worker_id),
            )
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                logger.debug("error closing outbox connection", exc_info=True)
