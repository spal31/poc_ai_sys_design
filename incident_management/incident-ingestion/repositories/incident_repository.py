"""Incident storage: the read model plus the atomic "state + outbox event" write.

``IncidentRepository`` is the protocol the services depend on. ``PostgresIncidentRepository`` is the
production implementation. ``save_batch`` writes incidents and their outbox events in ONE transaction, so
either both exist or neither does (RULES §8.1). Nothing here talks to Kafka.

Upsert rules (the row is keyed by ``incident_id``, i.e. one alert episode):

- the first-seen ``started_at`` is kept (it lives in the ``started_at`` column, which overrides the document on read) (a Kibana recovery carries ``started_at == ended_at``);
- a ``resolved`` row is final: later firing or resolved notifications of the episode don't change it;
- an outbox event whose ``event_id`` already exists means the notification was already processed
  (``duplicate``). Neither the incident nor the outbox is touched.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from core.config import PostgresSettings
from messaging.events import EventEnvelope
from provisioning import load_statements
from repositories.outbox_repository import (
    DEFAULT_TABLE as OUTBOX_TABLE,
)
from repositories.outbox_repository import (
    Connection,
    Cursor,
    _check_table,
    _default_connect,
    add_outbox_event,
)
from schemas.canonical import AlertSource, CanonicalIncident, IncidentStatus, Priority, Severity

DEFAULT_TABLE = "incidents"


class SaveOutcome(StrEnum):
    CREATED = "created"
    UPDATED = "updated"
    UNCHANGED = "unchanged"  # the episode was already resolved, so the stored row was kept
    DUPLICATE = "duplicate"  # this exact notification was already ingested


@dataclass(frozen=True, slots=True)
class IncidentQuery:
    """Filters for ``search``. ``None`` means no filter. Results are newest ``started_at`` first."""

    status: IncidentStatus | None = None
    severity: Severity | None = None
    priority: Priority | None = None
    service: str | None = None
    team: str | None = None
    environment: str | None = None
    source: AlertSource | None = None
    started_after: datetime | None = None
    started_before: datetime | None = None
    text: str | None = None  # case-insensitive substring of alert_name or title
    limit: int = 50
    offset: int = 0

    def __post_init__(self) -> None:
        if not 1 <= self.limit <= MAX_PAGE_SIZE:
            raise ValueError(f"limit must be between 1 and {MAX_PAGE_SIZE}")
        if self.offset < 0:
            raise ValueError("offset must be >= 0")
        if self.started_after and self.started_before and self.started_after > self.started_before:
            raise ValueError("started_after must not be later than started_before")


MAX_PAGE_SIZE = 200


class IncidentRepository(Protocol):
    def save_batch(
        self, items: Sequence[tuple[CanonicalIncident, EventEnvelope]]
    ) -> list[SaveOutcome]: ...

    def get(self, incident_id: str) -> CanonicalIncident | None: ...

    def search(self, query: IncidentQuery) -> tuple[list[CanonicalIncident], int]:
        """One page of matches and the total number of matches."""
        ...


def schema_ddl(table: str = DEFAULT_TABLE) -> list[str]:
    """Statements from ``provisioning/sql/002_incidents.sql``, with the table renamed if ``table`` isn't the default."""
    return load_statements("002_incidents.sql", _check_table(table), default_table=DEFAULT_TABLE)


def _document(incident: CanonicalIncident) -> str:
    return json.dumps(incident.model_dump(mode="json"), sort_keys=True, allow_nan=False)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class PostgresIncidentRepository:
    """Keeps one connection (serialized by a lock) and reconnects after any error, like the outbox relay."""

    def __init__(
        self,
        settings: PostgresSettings | None = None,
        *,
        connect: Callable[[], Connection] | None = None,
        table: str = DEFAULT_TABLE,
        outbox_table: str = OUTBOX_TABLE,
    ) -> None:
        if connect is None:
            if settings is None:
                raise ValueError("pass settings or connect")
            connect = _default_connect(settings)
        self._connect = connect
        self._table = _check_table(table)
        self._outbox_table = _check_table(outbox_table)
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
                self._conn = None
                for action in (conn.rollback, conn.close):
                    try:
                        action()
                    except Exception:  # noqa: BLE001 - the connection may already be gone
                        pass
                raise
            finally:
                try:
                    cursor.close()
                except Exception:  # noqa: BLE001
                    pass

    def create_schema(self) -> None:
        with self._transaction() as cur:
            for statement in schema_ddl(self._table):
                cur.execute(statement)

    def save_batch(self, items: Sequence[tuple[CanonicalIncident, EventEnvelope]]) -> list[SaveOutcome]:
        t = self._table
        outcomes: list[SaveOutcome] = []
        with self._transaction() as cur:  # one COMMIT for the whole batch: all rows or none
            for incident, envelope in items:
                if not add_outbox_event(cur, envelope, self._outbox_table):
                    outcomes.append(SaveOutcome.DUPLICATE)
                    continue
                cur.execute(
                    f"""
                    INSERT INTO {t}
                        (incident_id, source, severity, priority, status, service, team, environment,
                         alert_name, title, started_at, received_at, document)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (incident_id) DO UPDATE SET
                        severity = EXCLUDED.severity, priority = EXCLUDED.priority,
                        status = EXCLUDED.status, service = EXCLUDED.service, team = EXCLUDED.team,
                        environment = EXCLUDED.environment, alert_name = EXCLUDED.alert_name,
                        title = EXCLUDED.title,
                        started_at = LEAST({t}.started_at, EXCLUDED.started_at),
                        received_at = EXCLUDED.received_at,
                        document = EXCLUDED.document,
                        updated_at = now()
                    WHERE {t}.status <> 'resolved'
                    RETURNING (xmax = 0)
                    """,
                    (
                        incident.incident_id,
                        incident.source.value,
                        incident.severity.value,
                        incident.priority.value if incident.priority else None,
                        incident.status.value,
                        incident.service,
                        incident.team,
                        incident.environment,
                        incident.alert_name,
                        incident.title,
                        incident.started_at,
                        incident.received_at,
                        _document(incident),
                    ),
                )
                rows = cur.fetchall()
                if not rows:
                    outcomes.append(SaveOutcome.UNCHANGED)
                else:
                    outcomes.append(SaveOutcome.CREATED if rows[0][0] else SaveOutcome.UPDATED)
        return outcomes

    def get(self, incident_id: str) -> CanonicalIncident | None:
        with self._transaction() as cur:
            cur.execute(f"SELECT document, started_at FROM {self._table} WHERE incident_id = %s", (incident_id,))
            rows = cur.fetchall()
        return _to_incident(*rows[0][:2]) if rows else None

    def search(self, query: IncidentQuery) -> tuple[list[CanonicalIncident], int]:
        clauses: list[str] = []
        params: list[Any] = []

        def add(clause: str, value: Any) -> None:
            clauses.append(clause)
            params.append(value)

        if query.status:
            add("status = %s", query.status.value)
        if query.severity:
            add("severity = %s", query.severity.value)
        if query.priority:
            add("priority = %s", query.priority.value)
        if query.service:
            add("service = %s", query.service.strip().lower())
        if query.team:
            add("team = %s", query.team.strip().lower())
        if query.environment:
            add("environment = %s", query.environment.strip().lower())
        if query.source:
            add("source = %s", query.source.value)
        if query.started_after:
            add("started_at >= %s", query.started_after)
        if query.started_before:
            add("started_at <= %s", query.started_before)
        if query.text and query.text.strip():
            pattern = f"%{_escape_like(query.text.strip())}%"
            clauses.append("(alert_name ILIKE %s OR title ILIKE %s)")
            params.extend([pattern, pattern])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._transaction() as cur:
            cur.execute(f"SELECT count(*) FROM {self._table} {where}", tuple(params))
            total = int(cur.fetchall()[0][0])
            cur.execute(
                f"SELECT document, started_at FROM {self._table} {where} "
                "ORDER BY started_at DESC, incident_id LIMIT %s OFFSET %s",
                (*params, query.limit, query.offset),
            )
            rows = cur.fetchall()
        return [_to_incident(r[0], r[1]) for r in rows], total

    def close(self) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def _to_incident(document: Any, started_at: datetime) -> CanonicalIncident:
    """The ``started_at`` column wins over the document: it holds the first-seen start (see module docs)."""
    data = json.loads(document) if isinstance(document, (str, bytes)) else dict(document)
    data["started_at"] = started_at
    return CanonicalIncident.model_validate(data)
