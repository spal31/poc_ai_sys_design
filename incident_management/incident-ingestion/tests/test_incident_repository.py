"""PostgresIncidentRepository: transaction handling and query building with a fake DB-API connection.
The SQL itself is only exercised against a real PostgreSQL when ``OUTBOX_TEST_POSTGRES=1``."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from adapters import get_adapter
from core.config import IngestionSettings, PostgresSettings
from messaging.events import EventEnvelope
from repositories.incident_repository import (
    IncidentQuery,
    PostgresIncidentRepository,
    SaveOutcome,
    schema_ddl,
)
from schemas import IncidentStatus, Severity
from services import IngestionService, make_event_id


class Cur:
    def __init__(self, conn):
        self.conn, self.rowcount, self.rows = conn, 1, []

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        self.conn.executed.append((sql, tuple(params)))
        if self.conn.fail_on and self.conn.fail_on in sql:
            raise RuntimeError("boom")
        if sql.startswith("INSERT INTO outbox_events"):
            self.rowcount = 0 if self.conn.outbox_duplicate else 1
        if "RETURNING (xmax = 0)" in sql:
            self.rows = self.conn.upsert_rows
        elif sql.startswith("SELECT count"):
            self.rows = [(7,)]
        elif sql.startswith("SELECT document"):
            self.rows = self.conn.doc_rows

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class Conn:
    def __init__(self):
        self.executed, self.commits, self.rollbacks, self.closed = [], 0, 0, False
        self.fail_on, self.outbox_duplicate = None, False
        self.upsert_rows, self.doc_rows = [(True,)], []

    def cursor(self):
        return Cur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


@pytest.fixture
def pair(am_firing, fixed_clock):
    [incident] = get_adapter("prometheus", clock=fixed_clock).adapt(am_firing)
    env = EventEnvelope(make_event_id(incident), "signal.received", incident.incident_id,
                        incident.received_at, incident.model_dump(mode="json"))
    return incident, env


def test_save_batch_single_commit_with_outbox_insert(pair):
    conn = Conn()
    repo = PostgresIncidentRepository(connect=lambda: conn)
    assert repo.save_batch([pair, pair]) == [SaveOutcome.CREATED] * 2
    assert conn.commits == 1 and conn.rollbacks == 0
    kinds = [sql.split()[2] for sql, _ in conn.executed]
    assert kinds == ["outbox_events", "incidents"] * 2


def test_save_batch_outcomes_updated_and_unchanged(pair):
    conn = Conn()
    repo = PostgresIncidentRepository(connect=lambda: conn)
    conn.upsert_rows = [(False,)]
    assert repo.save_batch([pair]) == [SaveOutcome.UPDATED]
    conn.upsert_rows = []
    assert repo.save_batch([pair]) == [SaveOutcome.UNCHANGED]


def test_duplicate_outbox_event_skips_incident_write(pair):
    conn = Conn()
    conn.outbox_duplicate = True
    repo = PostgresIncidentRepository(connect=lambda: conn)
    assert repo.save_batch([pair]) == [SaveOutcome.DUPLICATE]
    assert all("INTO incidents" not in sql for sql, _ in conn.executed)


def test_failure_rolls_back_and_reconnects(pair):
    conns = [Conn(), Conn()]
    conns[0].fail_on = "INTO incidents"
    it = iter(conns)
    repo = PostgresIncidentRepository(connect=lambda: next(it))
    with pytest.raises(RuntimeError):
        repo.save_batch([pair])
    assert conns[0].commits == 0 and conns[0].rollbacks == 1 and conns[0].closed
    assert repo.save_batch([pair]) == [SaveOutcome.CREATED]
    assert conns[1].commits == 1


def test_started_at_is_not_overwritten_on_conflict(pair):
    conn = Conn()
    PostgresIncidentRepository(connect=lambda: conn).save_batch([pair])
    upsert = next(sql for sql, _ in conn.executed if "INTO incidents" in sql)
    assert "LEAST(incidents.started_at" in upsert and "WHERE incidents.status <> 'resolved'" in upsert


def test_get_reads_document_and_column_started_at(pair):
    incident, _ = pair
    conn = Conn()
    earlier = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    conn.doc_rows = [(incident.model_dump(mode="json"), earlier)]
    got = PostgresIncidentRepository(connect=lambda: conn).get(incident.incident_id)
    assert got is not None and got.started_at == earlier
    conn.doc_rows = []
    assert PostgresIncidentRepository(connect=lambda: conn).get("x") is None


def test_search_builds_parameterized_where_and_escapes_like():
    conn = Conn()
    repo = PostgresIncidentRepository(connect=lambda: conn)
    q = IncidentQuery(status=IncidentStatus.FIRING, severity=Severity.CRITICAL, service=" Pay ", text="50%_x", limit=10, offset=20)
    items, total = repo.search(q)
    assert (items, total) == ([], 7)
    count_sql, count_params = conn.executed[0]
    assert "status = %s AND severity = %s AND service = %s AND (alert_name ILIKE %s OR title ILIKE %s)" in count_sql
    assert count_params == ("firing", "critical", "pay", "%50\\%\\_x%", "%50\\%\\_x%")
    page_sql, page_params = conn.executed[1]
    assert "ORDER BY started_at DESC, incident_id LIMIT %s OFFSET %s" in page_sql
    assert page_params[-2:] == (10, 20)
    assert "Pay" not in count_sql  # values are never interpolated


def test_search_without_filters_has_no_where():
    conn = Conn()
    PostgresIncidentRepository(connect=lambda: conn).search(IncidentQuery())
    assert "WHERE" not in conn.executed[0][0]


@pytest.mark.parametrize("kwargs", [{"limit": 0}, {"limit": 201}, {"offset": -1}])
def test_query_bounds(kwargs):
    with pytest.raises(ValueError):
        IncidentQuery(**kwargs)


def test_query_rejects_inverted_range():
    with pytest.raises(ValueError):
        IncidentQuery(started_after=datetime(2026, 2, 1, tzinfo=UTC), started_before=datetime(2026, 1, 1, tzinfo=UTC))


def test_table_names_are_validated():
    with pytest.raises(ValueError):
        schema_ddl("x; DROP TABLE y")
    with pytest.raises(ValueError):
        PostgresIncidentRepository(connect=lambda: Conn(), table="bad name")


def test_settings_from_env_and_validation():
    s = IngestionSettings.from_env({"INGEST_DEFAULT_ENVIRONMENT": "staging", "INGEST_MAX_PAYLOAD_BYTES": "10"})
    assert (s.default_environment, s.max_payload_bytes) == ("staging", 10)
    with pytest.raises(ValueError):
        IngestionSettings.from_env({"INGEST_MAX_FUTURE_SKEW_SECONDS": "0"})
    with pytest.raises(ValueError):
        IngestionSettings.from_env({"INGEST_MAX_PAYLOAD_BYTES": "abc"})


# -- integration (needs PostgreSQL) -----------------------------------------------

pg = pytest.mark.skipif(os.environ.get("OUTBOX_TEST_POSTGRES") != "1", reason="set OUTBOX_TEST_POSTGRES=1 to run against PostgreSQL")


@pg
def test_pg_roundtrip_upsert_and_search(am_firing, am_resolved, fixed_clock):
    from repositories.outbox_repository import schema_ddl as outbox_ddl

    suffix = uuid.uuid4().hex[:8]
    table, outbox = f"t_inc_{suffix}", f"t_out_{suffix}"
    repo = PostgresIncidentRepository(PostgresSettings.from_env(), table=table, outbox_table=outbox)
    try:
        with repo._transaction() as cur:
            for stmt in outbox_ddl(outbox):
                cur.execute(stmt)
        repo.create_schema()
        svc = IngestionService(repo, clock=fixed_clock)
        [a] = svc.ingest("prometheus", am_firing).incidents
        assert a.outcome is SaveOutcome.CREATED
        assert svc.ingest("prometheus", am_firing).incidents[0].outcome is SaveOutcome.DUPLICATE
        [b] = svc.ingest("prometheus", am_resolved).incidents
        assert b.outcome is SaveOutcome.UPDATED
        got = repo.get(a.incident_id)
        assert got is not None and got.status is IncidentStatus.RESOLVED
        items, total = repo.search(IncidentQuery(text="pool", status=IncidentStatus.RESOLVED))
        assert total == 1 and items[0].incident_id == a.incident_id
    finally:
        with repo._transaction() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {table}")
            cur.execute(f"DROP TABLE IF EXISTS {outbox}")
        repo.close()
