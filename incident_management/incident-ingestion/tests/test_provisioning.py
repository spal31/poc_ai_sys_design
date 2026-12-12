import pytest

from core.config import KafkaSettings
from provisioning import (
    CONSUMER_GROUPS_FILE,
    TopicSpec,
    load_consumer_groups,
    load_statements,
    load_topics,
    split_statements,
    sql_files,
)
from repositories import incident_repository, outbox_repository


def test_sql_files_exist_in_order():
    assert [p.name for p in sql_files()] == ["001_outbox_events.sql", "002_incidents.sql"]


def test_split_statements_ignores_comments():
    sql = "-- c\nCREATE TABLE a (x INT);\n\n-- d\nCREATE INDEX i ON a (x);\n"
    assert split_statements(sql) == ["CREATE TABLE a (x INT)", "CREATE INDEX i ON a (x)"]


@pytest.mark.parametrize(("module", "default", "count"), [(outbox_repository, "outbox_events", 3), (incident_repository, "incidents", 4)])
def test_schema_ddl_comes_from_files_and_is_idempotent(module, default, count):
    stmts = module.schema_ddl()
    assert len(stmts) == count
    assert all("IF NOT EXISTS" in s for s in stmts)
    assert all(default in s for s in stmts)


def test_table_rename_applies_to_tables_and_indexes():
    stmts = outbox_repository.schema_ddl("t_out_1")
    assert "outbox_events" not in " ".join(stmts)
    assert "CREATE INDEX IF NOT EXISTS t_out_1_pending_idx ON t_out_1" in " ".join(stmts)


def test_load_statements_rejects_bad_table():
    with pytest.raises(ValueError):
        load_statements("001_outbox_events.sql", "x; drop", default_table="outbox_events")


def test_topics_file_matches_service_defaults():
    # The services fall back to KafkaSettings when auto-creating; keep the declared file in step.
    defaults = KafkaSettings()
    [signals] = [t for t in load_topics() if t.name == defaults.signals_topic]
    assert (signals.partitions, signals.replication_factor) == (defaults.topic_partitions, defaults.topic_replication_factor)


def test_consumer_groups_use_declared_topics():
    assert load_consumer_groups()
    with pytest.raises(ValueError, match="undeclared"):
        load_consumer_groups(CONSUMER_GROUPS_FILE, topics=[TopicSpec("other")])


def test_topic_spec_validation():
    with pytest.raises(ValueError):
        TopicSpec("t", partitions=0)


def test_create_topics_reports_created_and_existing():
    from kafka.errors import TopicAlreadyExistsError

    from messaging.kafka_producer import create_topics

    class Admin:
        def __init__(self):
            self.closed, self.calls = False, []

        def create_topics(self, new_topics, **kw):
            self.calls.append(new_topics[0])
            if new_topics[0].name == "old":
                raise TopicAlreadyExistsError()

        def close(self):
            self.closed = True

    admin = Admin()
    result = create_topics(KafkaSettings(), [TopicSpec("new", 5), TopicSpec("old")], lambda: admin)
    assert result == {"new": True, "old": False} and admin.closed
    assert admin.calls[0].num_partitions == 5
