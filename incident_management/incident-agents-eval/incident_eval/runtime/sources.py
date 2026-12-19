"""Where the worker gets events: the Kafka topic, or the file outbox directly (no broker needed)."""

import json
from typing import Protocol

from incident_eval.events.kafka import EventMessage
from incident_eval.events.outbox import FileEventOutbox


class EventSource(Protocol):
    def poll(self, timeout_s: float) -> list[EventMessage]: ...

    def close(self) -> None: ...


class DirectoryEventSource:
    """Reads pending outbox events. Acking moves the event to `published/`, so it is consumed once."""

    def __init__(self, outbox: FileEventOutbox) -> None:
        self._outbox = outbox

    def poll(self, timeout_s: float) -> list[EventMessage]:
        events = self._outbox.pending()[:1]
        return [EventMessage(json.loads(e.model_dump_json()),
                             lambda event_id=e.event_id: self._outbox.mark_published(event_id)) for e in events]

    def close(self) -> None:
        return None
