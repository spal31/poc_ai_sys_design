"""Runtime evaluation worker (HLD section 15.5).

Per event: validate, load the immutable snapshot, check identity, evaluate (deterministic first, then
judges), persist results, then acknowledge. The acknowledgement (Kafka offset commit) happens only after the
results are durable or the event is dead-lettered, so a crash re-delivers instead of losing it. Redelivery is
safe: a status record per event id makes the second delivery a no-op, and result keys are idempotent anyway.
"""

import asyncio
import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from incident_eval.context.store import SnapshotError, SnapshotStore, safe_name
from incident_eval.dispatcher import EvaluationDispatcher
from incident_eval.runtime.sources import EventSource
from incident_eval.schemas import StageEvent
from incident_eval.scoring.score_manager import ScoreManager

logger = logging.getLogger(__name__)


class Outcome(StrEnum):
    EVALUATED = "evaluated"
    DUPLICATE = "duplicate"
    DEAD_LETTERED = "dead_lettered"


class EvaluationWorker:
    def __init__(
        self,
        snapshots: SnapshotStore,
        dispatcher: EvaluationDispatcher,
        scores: ScoreManager,
        store_root: Path,
        *,
        max_attempts: int = 3,
        backoff_seconds: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._snapshots, self._dispatcher, self._scores = snapshots, dispatcher, scores
        self._status_dir, self._dlq_dir = store_root / "status", store_root / "dlq"
        self._max_attempts, self._backoff, self._sleep = max_attempts, backoff_seconds, sleep

    # ----- one event -------------------------------------------------------------------

    def handle(self, raw: Any) -> Outcome:  # noqa: ANN401 - untrusted until validated below
        try:
            event = StageEvent.model_validate(raw)
        except ValidationError:
            return self._dead_letter(raw, "invalid_event")
        if self._status_path(event.event_id).exists():
            return Outcome.DUPLICATE
        try:
            context = self._snapshots.load(incident_id=event.incident_id, execution_id=event.execution_id,
                                           stage=event.stage, version=event.context_version)
        except (SnapshotError, ValidationError, ValueError):
            return self._dead_letter(raw, "snapshot_unavailable")
        if context.trace_id != event.trace_id:
            return self._dead_letter(raw, "trace_id_mismatch")

        for attempt in range(1, self._max_attempts + 1):
            try:
                report = asyncio.run(self._dispatcher.evaluate(context))
                self._scores.record(context, report.results)
                break
            except OSError as err:  # transient store problem: bounded retry, then dead letter
                if attempt == self._max_attempts:
                    return self._dead_letter(raw, f"retry_exhausted:{type(err).__name__}")
                self._sleep(self._backoff * 2 ** (attempt - 1))
        self._write_status(event.event_id, {
            "event_id": event.event_id, "results": [r.score_name for r in report.results],
            "skipped": {s.evaluator_name: s.reason for s in report.skipped},
            "failures": [{"evaluator": f.evaluator_name, "status": f.status.value, "error": f.error_type}
                         for f in report.failures],
        })
        return Outcome.EVALUATED

    # ----- loop ------------------------------------------------------------------------

    def run(self, source: EventSource, *, should_stop: Callable[[], bool] = lambda: False,
            poll_timeout_s: float = 1.0, idle_exit: bool = False) -> int:
        """Process until stopped (or, with `idle_exit`, until the source is empty). Returns events handled."""
        handled = 0
        try:
            while not should_stop():
                messages = source.poll(poll_timeout_s)
                if not messages and idle_exit:
                    break
                for message in messages:
                    try:
                        self.handle(message.raw)
                    except Exception as err:  # noqa: BLE001 - never let one event stop the loop
                        logger.error("event_handling_failed error=%s", type(err).__name__)
                        self._dead_letter(message.raw, f"unexpected:{type(err).__name__}")
                    message.ack()
                    handled += 1
        finally:
            source.close()
        return handled

    # ----- persistence -----------------------------------------------------------------

    def _status_path(self, event_id: str) -> Path:
        return self._status_dir / f"{safe_name(event_id, kind='event_id')}.json"

    def _write_status(self, event_id: str, payload: dict[str, Any]) -> None:
        self._atomic_write(self._status_path(event_id), payload)

    def _dead_letter(self, raw: Any, reason: str) -> Outcome:  # noqa: ANN401
        blob = json.dumps(raw, default=str, sort_keys=True)
        name = hashlib.sha256(blob.encode()).hexdigest()[:24]
        self._atomic_write(self._dlq_dir / f"{name}.json", {"reason": reason, "event": raw})
        logger.error("event_dead_lettered reason=%s", reason)
        return Outcome.DEAD_LETTERED

    @staticmethod
    def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, default=str)
        os.replace(tmp, path)
