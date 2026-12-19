"""Kafka publisher and consumer for `incident-evaluation-events`. The only module that imports `kafka`.

Events are keyed by incident id (per-incident ordering). Producer: `acks=all`, idempotent retries. Consumer:
manual commit, one record per poll, so an offset is committed only after the worker has persisted a result or
dead-lettered the event."""

import json
import logging
from dataclasses import dataclass
from typing import Any

from incident_eval.config import EvalSettings
from incident_eval.schemas import StageEvent

logger = logging.getLogger(__name__)


class KafkaEventPublisher:
    def __init__(self, settings: EvalSettings) -> None:
        from kafka import KafkaProducer

        self._topic = settings.evaluation_topic
        self._producer = KafkaProducer(
            bootstrap_servers=[s.strip() for s in settings.kafka_bootstrap_servers.split(",") if s.strip()],
            acks="all", retries=5, client_id="incident-eval-relay",
            key_serializer=lambda k: k.encode(), value_serializer=lambda v: json.dumps(v).encode(),
        )

    def publish(self, event: StageEvent) -> None:
        self._producer.send(self._topic, key=event.incident_id, value=event.model_dump(mode="json")).get(timeout=10)

    def close(self) -> None:
        self._producer.close(timeout=5)


@dataclass
class EventMessage:
    """One event plus how to acknowledge it. `raw` is untrusted until validated against `StageEvent`."""

    raw: Any
    ack: Any  # Callable[[], None]


class KafkaEventSource:
    def __init__(self, settings: EvalSettings) -> None:
        from kafka import KafkaConsumer

        self._consumer = KafkaConsumer(
            settings.evaluation_topic,
            bootstrap_servers=[s.strip() for s in settings.kafka_bootstrap_servers.split(",") if s.strip()],
            group_id=settings.evaluation_group_id, client_id="incident-eval-worker",
            enable_auto_commit=False, auto_offset_reset="earliest", max_poll_records=1,
            max_poll_interval_ms=1_800_000,
        )

    def poll(self, timeout_s: float) -> list[EventMessage]:
        messages = []
        for records in self._consumer.poll(timeout_ms=int(timeout_s * 1000), max_records=1).values():
            for record in records:
                try:
                    raw: Any = json.loads(record.value)
                except (ValueError, TypeError):
                    raw = None  # poison: the worker dead-letters it
                messages.append(EventMessage(raw, self._consumer.commit))
        return messages

    def close(self) -> None:
        self._consumer.close()
