"""KafkaEventProducer: serialization, partition key, acks, error mapping and lifecycle.

Uses a fake ``KafkaProducer``. No broker is needed.
"""

from __future__ import annotations

import json
from collections import namedtuple
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import pytest
from kafka.errors import (
    InvalidRecordError,
    KafkaConnectionError,
    KafkaTimeoutError,
    MessageSizeTooLargeError,
    NotLeaderForPartitionError,
    TopicAlreadyExistsError,
    TopicAuthorizationFailedError,
    UnknownTopicOrPartitionError,
)

from core.config import KafkaSettings
from messaging.events import (
    EventEnvelope,
    PermanentPublishError,
    PublishReceipt,
    TransientPublishError,
)
from messaging.kafka_producer import (
    KafkaEventProducer,
    message_headers,
    message_key,
    producer_config,
    serialize_envelope,
)

EVENT_ID = UUID("6f1c2a52-58b4-4c39-9d0b-6a1f1f6c0a01")
OCCURRED_AT = datetime(2026, 12, 8, 10, 30, 0, tzinfo=UTC)
Metadata = namedtuple("Metadata", "topic partition offset")


def make_envelope(**overrides: Any) -> EventEnvelope:
    fields: dict[str, Any] = {
        "event_id": EVENT_ID,
        "event_type": "signal.received",
        "signal_id": "sig-db-pool-1",
        "occurred_at": OCCURRED_AT,
        "payload": {"incident_id": "abc", "severity": "critical", "labels": {"b": "2", "a": "1"}},
    }
    fields.update(overrides)
    return EventEnvelope(**fields)


class FakeFuture:
    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.result, self.error = result, error
        self.timeouts: list[float | None] = []

    def get(self, timeout: float | None = None) -> Any:
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        return self.result


class FakeKafkaClient:
    """Records ``send`` calls. ``outcomes`` is consumed per send: an exception to raise
    from ``send`` itself, a FakeFuture, or None for a successful ack."""

    def __init__(self, outcomes: list[Any] | None = None) -> None:
        self.outcomes = list(outcomes or [])
        self.sent: list[dict[str, Any]] = []
        self.futures: list[FakeFuture] = []
        self.flushed = self.closed = False

    def send(self, topic: str, value: bytes | None = None, key: bytes | None = None,
             headers: list[tuple[str, bytes]] | None = None) -> FakeFuture:
        self.sent.append({"topic": topic, "value": value, "key": key, "headers": headers})
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(outcome, BaseException):
            raise outcome
        future = outcome or FakeFuture(Metadata(topic, 2, 41 + len(self.sent)))
        self.futures.append(future)
        return future

    def flush(self, timeout: float | None = None) -> None:
        self.flushed = True

    def close(self, timeout: float | None = None) -> None:
        self.closed = True


@pytest.fixture
def settings() -> KafkaSettings:
    return KafkaSettings(signals_topic="incident.signals.test", delivery_timeout_ms=20_000)


def make_producer(settings: KafkaSettings, client: FakeKafkaClient) -> tuple[KafkaEventProducer, list[int]]:
    created: list[int] = []

    def factory() -> FakeKafkaClient:
        created.append(1)
        return client

    return KafkaEventProducer(settings, client_factory=factory), created


# -- serialization and partition key ---------------------------------------------


def test_serialized_value_is_the_envelope_as_compact_sorted_json() -> None:
    value = serialize_envelope(make_envelope())
    assert json.loads(value) == {
        "schema_version": 1,
        "event_id": str(EVENT_ID),
        "event_type": "signal.received",
        "signal_id": "sig-db-pool-1",
        "occurred_at": "2026-12-08T10:30:00Z",
        "payload": {"incident_id": "abc", "severity": "critical", "labels": {"a": "1", "b": "2"}},
    }
    assert b" " not in value
    assert value.index(b'"event_id"') < value.index(b'"event_type"') < value.index(b'"payload"')


def test_serialization_is_deterministic_regardless_of_payload_key_order() -> None:
    a = make_envelope(payload={"x": 1, "y": {"q": 1, "p": 2}})
    b = make_envelope(payload={"y": {"p": 2, "q": 1}, "x": 1})
    assert serialize_envelope(a) == serialize_envelope(b)


def test_non_utc_occurred_at_is_normalized_to_utc() -> None:
    ist = timezone(timedelta(hours=5, minutes=30))
    envelope = make_envelope(occurred_at=datetime(2026, 12, 8, 16, 0, tzinfo=ist))
    assert json.loads(serialize_envelope(envelope))["occurred_at"] == "2026-12-08T10:30:00Z"


def test_non_ascii_payload_round_trips_as_utf8() -> None:
    value = serialize_envelope(make_envelope(payload={"msg": "café ✓"}))
    assert json.loads(value.decode("utf-8"))["payload"]["msg"] == "café ✓"


@pytest.mark.parametrize("payload", [{"bad": {1, 2}}, {"bad": float("nan")}, {"bad": object()}])
def test_unserializable_payload_is_permanent_and_does_not_echo_values(payload: dict[str, Any]) -> None:
    with pytest.raises(PermanentPublishError) as info:
        serialize_envelope(make_envelope(payload=payload))
    assert "bad" not in str(info.value) and "nan" not in str(info.value).lower()


def test_message_key_is_signal_id() -> None:
    assert message_key(make_envelope(signal_id="sig-ü-42")) == "sig-ü-42".encode()


def test_headers_carry_event_identity() -> None:
    assert dict(message_headers(make_envelope())) == {
        "event_id": str(EVENT_ID).encode(),
        "event_type": b"signal.received",
        "schema_version": b"1",
        "content_type": b"application/json",
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [("signal_id", ""), ("signal_id", "   "), ("event_type", ""),
     ("occurred_at", datetime(2026, 12, 8, 10, 30)), ("event_id", str(EVENT_ID)), ("payload", [1])],
)
def test_envelope_rejects_invalid_fields(field: str, value: Any) -> None:
    with pytest.raises(ValueError):
        make_envelope(**{field: value})


# -- publish ---------------------------------------------------------------------


def test_publish_sends_to_configured_topic_keyed_by_signal_id_and_returns_ack(settings: KafkaSettings) -> None:
    client = FakeKafkaClient()
    producer, _ = make_producer(settings, client)
    envelope = make_envelope()

    receipt = producer.publish(envelope)

    assert receipt == PublishReceipt(topic="incident.signals.test", partition=2, offset=42)
    [sent] = client.sent
    assert sent["topic"] == "incident.signals.test"
    assert sent["key"] == b"sig-db-pool-1"
    assert sent["value"] == serialize_envelope(envelope)
    assert sent["headers"] == message_headers(envelope)


def test_publish_blocks_on_the_ack_with_a_bounded_timeout(settings: KafkaSettings) -> None:
    client = FakeKafkaClient()
    producer, _ = make_producer(settings, client)
    producer.publish(make_envelope())
    assert client.futures[0].timeouts == [21.0]  # delivery_timeout (20 s) + 1 s


def test_every_signal_event_is_keyed_by_its_own_signal_id(settings: KafkaSettings) -> None:
    client = FakeKafkaClient()
    producer, _ = make_producer(settings, client)
    for i, signal_id in enumerate(["sig-a", "sig-b", "sig-a"]):
        producer.publish(make_envelope(event_id=UUID(int=i + 1), signal_id=signal_id))
    assert [s["key"] for s in client.sent] == [b"sig-a", b"sig-b", b"sig-a"]


def test_republishing_the_same_event_sends_identical_bytes(settings: KafkaSettings) -> None:
    client = FakeKafkaClient([FakeFuture(error=KafkaTimeoutError())])
    producer, _ = make_producer(settings, client)
    envelope = make_envelope()

    with pytest.raises(TransientPublishError):
        producer.publish(envelope)
    producer.publish(envelope)

    first, second = client.sent
    assert first == second  # same event_id, key, value and headers on retry


def test_client_is_created_lazily_and_reused(settings: KafkaSettings) -> None:
    client = FakeKafkaClient()
    producer, created = make_producer(settings, client)
    assert created == []
    producer.publish(make_envelope())
    producer.publish(make_envelope(event_id=UUID(int=9)))
    assert created == [1]


def test_connection_failure_is_transient_and_reconnects_on_next_publish(settings: KafkaSettings) -> None:
    client = FakeKafkaClient()
    calls: list[int] = []

    def factory() -> FakeKafkaClient:
        calls.append(1)
        if len(calls) == 1:
            raise KafkaConnectionError("brokers unreachable")
        return client

    producer = KafkaEventProducer(settings, client_factory=factory)
    with pytest.raises(TransientPublishError, match="cannot connect"):
        producer.publish(make_envelope())
    assert producer.publish(make_envelope()).offset == 42
    assert len(calls) == 2


@pytest.mark.parametrize(
    "error",
    [
        KafkaTimeoutError("ack timed out"),
        NotLeaderForPartitionError(),
        UnknownTopicOrPartitionError(),
        KafkaConnectionError(),
        TopicAuthorizationFailedError(),  # non-retriable in Kafka, but an operator can fix it
        OSError("socket closed"),
    ],
)
@pytest.mark.parametrize("stage", ["send", "ack"])
def test_broker_and_cluster_errors_are_transient(settings: KafkaSettings, error: Exception, stage: str) -> None:
    outcome = error if stage == "send" else FakeFuture(error=error)
    producer, _ = make_producer(settings, FakeKafkaClient([outcome]))
    with pytest.raises(TransientPublishError) as info:
        producer.publish(make_envelope())
    assert info.value.retriable is True
    assert info.value.__cause__ is error


@pytest.mark.parametrize("error", [MessageSizeTooLargeError(), InvalidRecordError()])
@pytest.mark.parametrize("stage", ["send", "ack"])
def test_record_level_errors_are_permanent(settings: KafkaSettings, error: Exception, stage: str) -> None:
    outcome = error if stage == "send" else FakeFuture(error=error)
    producer, _ = make_producer(settings, FakeKafkaClient([outcome]))
    with pytest.raises(PermanentPublishError) as info:
        producer.publish(make_envelope())
    assert info.value.retriable is False


def test_unserializable_payload_fails_before_contacting_kafka(settings: KafkaSettings) -> None:
    client = FakeKafkaClient()
    producer, created = make_producer(settings, client)
    with pytest.raises(PermanentPublishError):
        producer.publish(make_envelope(payload={"x": {1}}))
    assert created == [] and client.sent == []


def test_unexpected_errors_are_not_masked(settings: KafkaSettings) -> None:
    producer, _ = make_producer(settings, FakeKafkaClient([RuntimeError("bug")]))
    with pytest.raises(RuntimeError, match="bug"):
        producer.publish(make_envelope())


# -- configuration, topic and lifecycle ------------------------------------------


def test_producer_config_requires_full_acks_and_idempotence(settings: KafkaSettings) -> None:
    config = producer_config(settings)
    assert config["acks"] == "all"
    assert config["enable_idempotence"] is True
    assert config["max_in_flight_requests_per_connection"] <= 5  # ordering-safe with idempotence
    assert config["bootstrap_servers"] == ["localhost:9092"]
    assert config["delivery_timeout_ms"] == 20_000


def test_producer_config_is_accepted_by_kafka_python(settings: KafkaSettings) -> None:
    from kafka import KafkaProducer

    unknown = set(producer_config(settings)) - set(KafkaProducer.DEFAULT_CONFIG)
    assert unknown == set()


class FakeAdmin:
    def __init__(self, error: Exception | None = None) -> None:
        self.error, self.created, self.closed = error, [], False

    def create_topics(self, new_topics: Any, **kwargs: Any) -> None:
        self.created.extend(new_topics)
        if self.error:
            raise self.error

    def close(self) -> None:
        self.closed = True


def test_ensure_topic_creates_topic_with_configured_partitions() -> None:
    settings = KafkaSettings(signals_topic="sig", topic_partitions=6, topic_replication_factor=1)
    admin = FakeAdmin()
    producer = KafkaEventProducer(settings, client_factory=FakeKafkaClient, admin_factory=lambda: admin)
    assert producer.ensure_topic() is True
    [topic] = admin.created
    assert (topic.name, topic.num_partitions, topic.replication_factor) == ("sig", 6, 1)
    assert admin.closed


def test_ensure_topic_tolerates_existing_topic(settings: KafkaSettings) -> None:
    admin = FakeAdmin(TopicAlreadyExistsError())
    producer = KafkaEventProducer(settings, client_factory=FakeKafkaClient, admin_factory=lambda: admin)
    assert producer.ensure_topic() is False
    assert admin.closed


def test_ensure_topic_propagates_other_errors_and_closes_admin(settings: KafkaSettings) -> None:
    admin = FakeAdmin(TopicAuthorizationFailedError())
    producer = KafkaEventProducer(settings, client_factory=FakeKafkaClient, admin_factory=lambda: admin)
    with pytest.raises(TopicAuthorizationFailedError):
        producer.ensure_topic()
    assert admin.closed


def test_close_flushes_closes_and_is_idempotent(settings: KafkaSettings) -> None:
    client = FakeKafkaClient()
    with make_producer(settings, client)[0] as producer:
        producer.publish(make_envelope())
    assert client.flushed and client.closed
    producer.close()  # second close is a no-op
    with pytest.raises(TransientPublishError, match="closed"):
        producer.publish(make_envelope())


def test_close_without_publishing_never_connects(settings: KafkaSettings) -> None:
    producer, created = make_producer(settings, FakeKafkaClient())
    producer.close()
    assert created == []


# -- settings --------------------------------------------------------------------


def test_kafka_settings_from_env() -> None:
    settings = KafkaSettings.from_env(
        {"KAFKA_BOOTSTRAP_SERVERS": "k1:9092, k2:9092", "KAFKA_SIGNALS_TOPIC": "t",
         "KAFKA_TOPIC_PARTITIONS": "12", "KAFKA_CREATE_TOPIC": "false"}
    )
    assert settings.bootstrap_servers == ("k1:9092", "k2:9092")
    assert (settings.signals_topic, settings.topic_partitions, settings.create_topic) == ("t", 12, False)
    assert settings.max_publish_seconds == (10_000 + 30_000) / 1000 + 1


@pytest.mark.parametrize(
    "env",
    [{"KAFKA_TOPIC_PARTITIONS": "0"}, {"KAFKA_TOPIC_PARTITIONS": "three"},
     {"KAFKA_CREATE_TOPIC": "maybe"}, {"KAFKA_BOOTSTRAP_SERVERS": " , "},
     {"KAFKA_REQUEST_TIMEOUT_MS": "60000", "KAFKA_DELIVERY_TIMEOUT_MS": "30000"}],
)
def test_kafka_settings_reject_invalid_env(env: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        KafkaSettings.from_env(env)
