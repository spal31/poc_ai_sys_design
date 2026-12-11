"""Broker-neutral messaging contract.

The outbox worker depends only on this module. It never imports Kafka. A
publisher (``messaging.kafka_producer.KafkaEventProducer`` in production, a fake in
tests) satisfies ``EventPublisher`` and translates broker failures into
``TransientPublishError`` (retry later) or ``PermanentPublishError`` (dead-letter now).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar, Protocol
from uuid import UUID

ENVELOPE_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class EventEnvelope:
    """One domain event as it travels through the outbox and onto the broker.

    ``event_id`` is assigned once, when the event is written to the outbox, and is
    never regenerated. Every retry republishes the same id, so consumers deduplicate
    on it (at-least-once delivery). ``signal_id`` is the partition key, so all events
    for one signal land on one partition in outbox order.
    """

    event_id: UUID
    event_type: str
    signal_id: str
    occurred_at: datetime
    payload: Mapping[str, Any]
    schema_version: int = ENVELOPE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, UUID):
            raise ValueError("event_id must be a UUID")
        if not self.event_type or not self.event_type.strip():
            raise ValueError("event_type must be non-empty")
        if not self.signal_id or not self.signal_id.strip():
            raise ValueError("signal_id must be non-empty: it is the partition key")
        if self.occurred_at.tzinfo is None or self.occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must be timezone-aware")
        if not isinstance(self.payload, Mapping):
            raise ValueError("payload must be a JSON object")
        object.__setattr__(self, "occurred_at", self.occurred_at.astimezone(UTC))

    @property
    def partition_key(self) -> str:
        return self.signal_id

    def to_dict(self) -> dict[str, Any]:
        """The JSON-ready wire form. Field names are part of the consumer contract."""
        return {
            "schema_version": self.schema_version,
            "event_id": str(self.event_id),
            "event_type": self.event_type,
            "signal_id": self.signal_id,
            "occurred_at": self.occurred_at.isoformat().replace("+00:00", "Z"),
            "payload": dict(self.payload),
        }


@dataclass(frozen=True, slots=True)
class PublishReceipt:
    """Broker acknowledgement: where the event was durably written."""

    topic: str
    partition: int
    offset: int


@dataclass(frozen=True, slots=True)
class OutboxRecord:
    """A claimed outbox row. ``sequence`` is the row's insertion order."""

    sequence: int
    envelope: EventEnvelope
    attempts: int

    @property
    def event_id(self) -> UUID:
        return self.envelope.event_id

    @property
    def signal_id(self) -> str:
        return self.envelope.signal_id


class PublishError(Exception):
    """Base class for publish failures. ``retriable`` decides retry vs dead-letter."""

    retriable: ClassVar[bool] = True


class TransientPublishError(PublishError):
    """The broker may accept the same event later (timeout, leader change, broker down)."""

    retriable = True


class PermanentPublishError(PublishError):
    """Retrying the same event can never succeed (too large, not serializable)."""

    retriable = False


class EventPublisher(Protocol):
    def publish(self, envelope: EventEnvelope) -> PublishReceipt:
        """Publish and block until the broker acknowledges.

        Returns only after the broker has acked. Raises ``PublishError`` on failure.
        """
        ...
