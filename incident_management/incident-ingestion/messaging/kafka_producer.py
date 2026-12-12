"""Kafka infrastructure for publishing outbox events.

This is the only module that imports ``kafka``. It owns:

- **connection management:** a lazily created ``KafkaProducer``. If brokers are down
  at startup, the first publish raises a transient error and the next attempt
  reconnects.
- **topic configuration:** ``ensure_topic`` creates the signals topic if it is missing.
- **serialization:** deterministic JSON bytes, the ``signal_id`` key and id headers
  (``serialize_envelope``, ``message_key``, ``message_headers``).
- **acknowledgements:** ``acks=all`` with idempotence on. ``publish`` blocks until the
  broker acks and returns the partition and offset.
- **error handling:** each failure is mapped to ``TransientPublishError`` or
  ``PermanentPublishError``.

Error policy: only errors about the record itself are permanent (oversized or
invalid record, unserializable payload). Configuration and cluster problems
(unknown topic, ACL denied, broker down, timeouts) are transient even when Kafka
marks them non-retriable. An operator can fix them, and dead-lettering every event
in the meantime would lose data. The outbox's ``max_attempts`` still bounds them.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from kafka import KafkaProducer
from kafka.admin import KafkaAdminClient, NewTopic
from kafka.errors import (
    InvalidRecordError,
    KafkaError,
    MessageSizeTooLargeError,
    RecordListTooLargeError,
    TopicAlreadyExistsError,
)

from core.config import KafkaSettings
from messaging.events import (
    EventEnvelope,
    PermanentPublishError,
    PublishReceipt,
    TransientPublishError,
)
from provisioning import TopicSpec

logger = logging.getLogger(__name__)

CONTENT_TYPE = "application/json"

# Errors about the record itself. Retrying the identical bytes can never succeed.
PERMANENT_KAFKA_ERRORS: tuple[type[KafkaError], ...] = (
    MessageSizeTooLargeError,
    RecordListTooLargeError,
    InvalidRecordError,
)


class RecordFuture(Protocol):
    def get(self, timeout: float | None = None) -> Any: ...


class ProducerClient(Protocol):
    """The subset of ``kafka.KafkaProducer`` this module uses. Tests supply a fake."""

    def send(
        self,
        topic: str,
        value: bytes | None = None,
        key: bytes | None = None,
        headers: list[tuple[str, bytes]] | None = None,
    ) -> RecordFuture: ...

    def flush(self, timeout: float | None = None) -> None: ...

    def close(self, timeout: float | None = None) -> None: ...


class AdminClient(Protocol):
    def create_topics(self, new_topics: Sequence[NewTopic], **kwargs: Any) -> Any: ...

    def close(self) -> None: ...


def create_topics(
    settings: KafkaSettings,
    specs: Sequence[TopicSpec],
    admin_factory: Callable[[], AdminClient] | None = None,
) -> dict[str, bool]:
    """Create each declared topic (see ``provisioning/kafka/topics.json``). Maps name -> created by this call.

    Existing topics are left alone (their partitions and config are NOT altered). Other errors propagate.
    """
    factory = admin_factory or (
        lambda: KafkaAdminClient(
            bootstrap_servers=list(settings.bootstrap_servers),
            client_id=f"{settings.client_id}-admin",
            request_timeout_ms=settings.request_timeout_ms,
        )
    )
    admin = factory()
    result: dict[str, bool] = {}
    try:
        for spec in specs:
            try:
                admin.create_topics(
                    [
                        NewTopic(
                            name=spec.name,
                            num_partitions=spec.partitions,
                            replication_factor=spec.replication_factor,
                            topic_configs=dict(spec.config) or None,
                        )
                    ]
                )
                result[spec.name] = True
                logger.info("created kafka topic %s", spec.name)
            except TopicAlreadyExistsError:
                result[spec.name] = False
    finally:
        admin.close()
    return result


def serialize_envelope(envelope: EventEnvelope) -> bytes:
    """Compact JSON with sorted keys. The same envelope always gives the same bytes.

    Raises ``PermanentPublishError`` if the payload is not JSON-serializable
    (including NaN or Infinity, which are not valid JSON).
    """
    try:
        text = json.dumps(
            envelope.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        # The message names the offending type or value class, never the payload.
        raise PermanentPublishError(f"payload is not JSON-serializable: {type(exc).__name__}") from exc
    return text.encode("utf-8")


def message_key(envelope: EventEnvelope) -> bytes:
    """Partition key: ``signal_id``, so one signal's events keep their order on one partition."""
    return envelope.partition_key.encode("utf-8")


def message_headers(envelope: EventEnvelope) -> list[tuple[str, bytes]]:
    """Headers let consumers dedupe and route without parsing the body."""
    return [
        ("event_id", str(envelope.event_id).encode("ascii")),
        ("event_type", envelope.event_type.encode("utf-8")),
        ("schema_version", str(envelope.schema_version).encode("ascii")),
        ("content_type", CONTENT_TYPE.encode("ascii")),
    ]


def producer_config(settings: KafkaSettings) -> dict[str, Any]:
    """``KafkaProducer`` kwargs. ``acks=all`` with idempotence is fixed, not configurable.

    The worker waits for every ack before updating the outbox, so weaker acks would
    mark events published that a broker failover could still lose. Idempotence stops
    the client's internal retries from duplicating or reordering records within a
    partition.
    """
    return {
        "bootstrap_servers": list(settings.bootstrap_servers),
        "client_id": settings.client_id,
        "acks": "all",
        "enable_idempotence": True,
        "max_in_flight_requests_per_connection": 5,
        "request_timeout_ms": settings.request_timeout_ms,
        "delivery_timeout_ms": settings.delivery_timeout_ms,
        "max_block_ms": settings.max_block_ms,
        "linger_ms": 0,
    }


def _describe(exc: BaseException) -> str:
    message = str(exc)
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


class KafkaEventProducer:
    """Publishes ``EventEnvelope``s to the configured signals topic. Satisfies ``EventPublisher``.

    Thread-safe. One instance holds one underlying ``KafkaProducer``.
    """

    def __init__(
        self,
        settings: KafkaSettings,
        *,
        client_factory: Callable[[], ProducerClient] | None = None,
        admin_factory: Callable[[], AdminClient] | None = None,
    ) -> None:
        self._settings = settings
        self._client_factory = client_factory or (
            lambda: KafkaProducer(**producer_config(settings))
        )
        self._admin_factory = admin_factory or (
            lambda: KafkaAdminClient(
                bootstrap_servers=list(settings.bootstrap_servers),
                client_id=f"{settings.client_id}-admin",
                request_timeout_ms=settings.request_timeout_ms,
            )
        )
        self._client: ProducerClient | None = None
        self._lock = threading.Lock()
        self._closed = False

    @property
    def topic(self) -> str:
        return self._settings.signals_topic

    @property
    def ack_timeout_seconds(self) -> float:
        # delivery_timeout_ms bounds the client's own retries. The extra second
        # lets the client's error surface before our wait gives up.
        return self._settings.delivery_timeout_ms / 1000 + 1.0

    def _get_client(self) -> ProducerClient:
        with self._lock:
            if self._closed:
                raise TransientPublishError("producer is closed")
            if self._client is None:
                try:
                    self._client = self._client_factory()
                except (KafkaError, OSError) as exc:
                    raise TransientPublishError(f"cannot connect to Kafka: {_describe(exc)}") from exc
                logger.info(
                    "kafka producer connected",
                    extra={"bootstrap_servers": ",".join(self._settings.bootstrap_servers)},
                )
            return self._client

    def publish(self, envelope: EventEnvelope) -> PublishReceipt:
        value = serialize_envelope(envelope)  # PermanentPublishError before any I/O
        client = self._get_client()
        try:
            future = client.send(
                self.topic,
                value=value,
                key=message_key(envelope),
                headers=message_headers(envelope),
            )
            metadata = future.get(timeout=self.ack_timeout_seconds)
        except PERMANENT_KAFKA_ERRORS as exc:
            raise PermanentPublishError(_describe(exc)) from exc
        except (KafkaError, OSError) as exc:
            raise TransientPublishError(_describe(exc)) from exc
        return PublishReceipt(
            topic=metadata.topic, partition=int(metadata.partition), offset=int(metadata.offset)
        )

    def ensure_topic(self) -> bool:
        """Create the signals topic if it is missing. Returns True if this call created it.

        Errors other than "already exists" propagate. Call this at startup, where
        failing fast is wanted.
        """
        admin = self._admin_factory()
        try:
            admin.create_topics(
                [
                    NewTopic(
                        name=self.topic,
                        num_partitions=self._settings.topic_partitions,
                        replication_factor=self._settings.topic_replication_factor,
                    )
                ]
            )
        except TopicAlreadyExistsError:
            return False
        finally:
            admin.close()
        logger.info("created kafka topic %s", self.topic)
        return True

    def close(self, timeout: float | None = 10.0) -> None:
        """Flush in-flight records and close. Idempotent."""
        with self._lock:
            client, self._client = self._client, None
            self._closed = True
        if client is None:
            return
        try:
            client.flush(timeout=timeout)
        finally:
            client.close(timeout=timeout)

    def __enter__(self) -> KafkaEventProducer:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
