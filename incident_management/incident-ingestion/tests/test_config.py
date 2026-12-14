"""Settings parsing: env vars are read with defaults and bad values fail at construction (startup)."""

import pytest

from core.config import IngestionSettings, KafkaSettings, OutboxSettings, PostgresSettings


def test_defaults_when_env_is_empty():
    assert IngestionSettings.from_env({}) == IngestionSettings()
    assert OutboxSettings.from_env({}) == OutboxSettings()
    assert KafkaSettings.from_env({}) == KafkaSettings()
    assert PostgresSettings.from_env({}) == PostgresSettings()


def test_blank_values_fall_back_to_defaults():
    assert IngestionSettings.from_env({"INGEST_MAX_PAYLOAD_BYTES": "   "}).max_payload_bytes == 1_048_576


def test_ingestion_overrides():
    s = IngestionSettings.from_env(
        {"INGEST_DEFAULT_ENVIRONMENT": "staging", "INGEST_MAX_PAYLOAD_BYTES": "2048", "INGEST_MAX_FUTURE_SKEW_SECONDS": "1.5"}
    )
    assert (s.default_environment, s.max_payload_bytes, s.max_future_skew_seconds) == ("staging", 2048, 1.5)


@pytest.mark.parametrize(
    ("cls", "env"),
    [
        (IngestionSettings, {"INGEST_MAX_PAYLOAD_BYTES": "lots"}),
        (IngestionSettings, {"INGEST_MAX_PAYLOAD_BYTES": "0"}),
        (IngestionSettings, {"INGEST_MAX_PAYLOAD_BYTES": "-5"}),
        (IngestionSettings, {"INGEST_MAX_FUTURE_SKEW_SECONDS": "nan-ish"}),
        (OutboxSettings, {"OUTBOX_BATCH_SIZE": "0"}),
        (OutboxSettings, {"OUTBOX_MAX_ATTEMPTS": "x"}),
        (OutboxSettings, {"OUTBOX_BACKOFF_BASE_SECONDS": "10", "OUTBOX_BACKOFF_MAX_SECONDS": "5"}),
        (OutboxSettings, {"OUTBOX_CREATE_SCHEMA": "maybe"}),
        (KafkaSettings, {"KAFKA_REQUEST_TIMEOUT_MS": "9000", "KAFKA_DELIVERY_TIMEOUT_MS": "1000"}),
        (KafkaSettings, {"KAFKA_BOOTSTRAP_SERVERS": " , "}),
        (KafkaSettings, {"KAFKA_TOPIC_PARTITIONS": "0"}),
        (PostgresSettings, {"POSTGRES_PORT": "0"}),
        (PostgresSettings, {"POSTGRES_PORT": "abc"}),
    ],
)
def test_invalid_env_fails_fast(cls, env):
    with pytest.raises(ValueError):
        cls.from_env(env)


def test_blank_default_environment_rejected():
    with pytest.raises(ValueError):
        IngestionSettings(default_environment="  ")


@pytest.mark.parametrize(("raw", "expected"), [("1", True), ("YES", True), ("off", False), ("0", False)])
def test_bool_parsing(raw, expected):
    assert OutboxSettings.from_env({"OUTBOX_CREATE_SCHEMA": raw}).create_schema is expected


def test_kafka_servers_split_and_trimmed():
    s = KafkaSettings.from_env({"KAFKA_BOOTSTRAP_SERVERS": "a:1, b:2 ,"})
    assert s.bootstrap_servers == ("a:1", "b:2")


def test_postgres_password_never_in_repr():
    s = PostgresSettings.from_env({"POSTGRES_PASSWORD": "s3cr3t-value"})
    assert s.password == "s3cr3t-value"
    assert "s3cr3t-value" not in repr(s) and "s3cr3t-value" not in str(s)
