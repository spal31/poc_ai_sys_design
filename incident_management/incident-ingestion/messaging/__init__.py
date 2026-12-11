"""Transactional-outbox messaging.

``messaging.events`` is the broker-neutral contract, ``messaging.outbox_publisher``
is the relay worker, and ``messaging.kafka_producer`` is the Kafka implementation of
``EventPublisher``. The Kafka module is deliberately not re-exported here, so
importing this package never imports ``kafka``.
"""

from messaging.events import (
    ENVELOPE_SCHEMA_VERSION,
    EventEnvelope,
    EventPublisher,
    OutboxRecord,
    PermanentPublishError,
    PublishError,
    PublishReceipt,
    TransientPublishError,
)
from messaging.outbox_publisher import BatchResult, OutboxPublisher, OutboxRepository

__all__ = [
    "ENVELOPE_SCHEMA_VERSION",
    "BatchResult",
    "EventEnvelope",
    "EventPublisher",
    "OutboxPublisher",
    "OutboxRecord",
    "OutboxRepository",
    "PermanentPublishError",
    "PublishError",
    "PublishReceipt",
    "TransientPublishError",
]
