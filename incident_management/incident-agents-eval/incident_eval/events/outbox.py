"""File outbox for stage events (stand-in for the transactional outbox of HLD 15.3).

The sink writes the snapshot and the event to disk before the workflow moves on; `relay_pending` publishes
them to Kafka later. A crash between persisting and publishing therefore loses nothing, and the workflow never
waits on broker latency. Event ids are deterministic, so publishing twice is harmless (the worker dedupes)."""

import json
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from incident_eval.context.store import safe_name
from incident_eval.schemas import StageEvent


class EventPublisher(Protocol):
    def publish(self, event: StageEvent) -> None: ...

    def close(self) -> None: ...


def make_event_id(execution_id: str, stage: str, version: int) -> str:
    return f"{execution_id}:{stage}:v{version}"


class FileEventOutbox:
    """Files are named `<time_ns>__<event_id>.json`, so listing in name order is emission order."""

    def __init__(self, root: Path) -> None:
        self._pending = root / "outbox" / "pending"
        self._published = root / "outbox" / "published"

    @staticmethod
    def _suffix(event_id: str) -> str:
        return f"__{safe_name(event_id, kind='event_id')}.json"

    def _find(self, folder: Path, event_id: str) -> Path | None:
        return next(iter(folder.glob(f"*{self._suffix(event_id)}")), None) if folder.exists() else None

    def add(self, event: StageEvent) -> None:
        """Idempotent on the event id: re-adding a pending or already-published event is a no-op."""
        if self._find(self._pending, event.event_id) or self._find(self._published, event.event_id):
            return
        self._pending.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._pending, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(event.model_dump_json())
        os.replace(tmp, self._pending / f"{time.time_ns():020d}{self._suffix(event.event_id)}")

    def pending(self) -> list[StageEvent]:
        if not self._pending.exists():
            return []
        return [StageEvent.model_validate(json.loads(p.read_text(encoding="utf-8")))
                for p in sorted(self._pending.glob("*.json"))]

    def mark_published(self, event_id: str) -> None:
        path = self._find(self._pending, event_id)
        if path is None:
            return
        self._published.mkdir(parents=True, exist_ok=True)
        path.replace(self._published / path.name)


def relay_pending(outbox: FileEventOutbox, publisher: EventPublisher, *,
                  on_error: Callable[[str, Exception], None] | None = None) -> int:
    """Publish pending events in order. Stops at the first failure so ordering holds; returns the count sent."""
    sent = 0
    for event in outbox.pending():
        try:
            publisher.publish(event)
        except Exception as err:  # noqa: BLE001 - broker outage: leave the rest pending
            if on_error:
                on_error(event.event_id, err)
            break
        outbox.mark_published(event.event_id)
        sent += 1
    return sent
