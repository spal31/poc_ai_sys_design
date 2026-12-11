"""Transactional-outbox relay: PostgreSQL ``outbox_events`` → Kafka.

Domain code writes an event row in the same database transaction as its state
change (``repositories.outbox_repository.add_outbox_event``). This worker relays
those rows to the broker:

1. **Claim** a batch of due, pending rows under a time-limited lease (``claim_batch``).
2. **Publish** each row and block until the broker acknowledges it.
3. **Mark published** only after the ack (``mark_published``).
4. On a transient failure, **retry** with capped exponential backoff and jitter
   (``schedule_retry``). On a permanent failure, or once ``max_attempts`` is reached,
   **dead-letter** the row (``mark_failed``, status ``failed``).

Delivery is at-least-once. A crash between the ack and ``mark_published`` makes
the lease expire and the row is republished with the **same** ``event_id``, so
consumers must dedupe on ``event_id``. Every state update is idempotent.

Ordering: events for one ``signal_id`` are published in outbox order. The claim
query never hands out an event while an earlier pending event for the same signal
is backing off or leased. Within a batch, once one event of a signal fails
transiently, the rest of that signal's events are released unpublished. A
dead-lettered event no longer blocks its signal.

This module depends on ``messaging.events`` only. The Kafka and Postgres
implementations are wired in ``main``.

Run from ``incident-ingestion/``:  ``python -m messaging.outbox_publisher``
"""

from __future__ import annotations

import logging
import os
import random
import signal
import socket
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from core.config import OutboxSettings
from messaging.events import (
    EventPublisher,
    OutboxRecord,
    PermanentPublishError,
    PublishReceipt,
)

logger = logging.getLogger(__name__)

MAX_ERROR_LENGTH = 1000


class OutboxRepository(Protocol):
    """Persistence port for the outbox. ``repositories.outbox_repository`` implements it.

    Every mutating call except ``mark_published`` only touches rows that are still
    ``pending`` and leased by ``worker_id``. ``mark_published`` records the broker's
    ack whoever holds the lease, because the ack is the truth. All calls are
    idempotent: repeating one is a no-op that returns False.
    """

    def claim_batch(
        self, worker_id: str, limit: int, lease_seconds: float
    ) -> Sequence[OutboxRecord]: ...

    def mark_published(self, event_id: UUID, receipt: PublishReceipt) -> bool: ...

    def schedule_retry(
        self, event_id: UUID, worker_id: str, attempts: int, delay_seconds: float, error: str
    ) -> bool: ...

    def mark_failed(self, event_id: UUID, worker_id: str, attempts: int, error: str) -> bool: ...

    def release(self, event_ids: Sequence[UUID], worker_id: str) -> int: ...


class Outcome(StrEnum):
    PUBLISHED = "published"
    RETRY_SCHEDULED = "retry_scheduled"
    FAILED = "failed"
    DEFERRED = "deferred"


@dataclass(frozen=True, slots=True)
class BatchResult:
    claimed: int = 0
    published: int = 0
    retried: int = 0
    failed: int = 0
    deferred: int = 0


def backoff_delay(
    attempt: int,
    base_seconds: float,
    max_seconds: float,
    rand: Callable[[], float] = random.random,
) -> float:
    """Capped exponential backoff with "equal jitter".

    ``attempt`` is 1-based. The delay lies in ``[d/2, d]`` with
    ``d = min(max, base * 2**(attempt-1))``. The jitter spreads out retries from
    rows that failed together, for example during a broker outage.
    """
    if attempt < 1:
        raise ValueError("attempt is 1-based")
    exponent = min(attempt - 1, 62)  # avoid float overflow on absurd attempt counts
    delay = min(max_seconds, base_seconds * (2**exponent))
    return delay * (0.5 + 0.5 * rand())


def _describe(exc: BaseException) -> str:
    message = str(exc)
    text = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    return text[:MAX_ERROR_LENGTH]


def default_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


class OutboxPublisher:
    def __init__(
        self,
        repository: OutboxRepository,
        publisher: EventPublisher,
        settings: OutboxSettings,
        *,
        publish_timeout_seconds: float,
        worker_id: str | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        rand: Callable[[], float] = random.random,
    ) -> None:
        """``publish_timeout_seconds`` is the longest one ``publisher.publish`` call can block.

        The worker stops publishing from a batch once the remaining lease is shorter
        than that, so a row is never published after another worker could have
        re-claimed it.
        """
        if publish_timeout_seconds <= 0:
            raise ValueError("publish_timeout_seconds must be > 0")
        if settings.lease_seconds <= publish_timeout_seconds:
            raise ValueError(
                f"lease_seconds ({settings.lease_seconds}) must exceed the publish timeout "
                f"({publish_timeout_seconds}), or leases expire mid-publish"
            )
        self._repo = repository
        self._publisher = publisher
        self._settings = settings
        self._publish_timeout = publish_timeout_seconds
        self.worker_id = worker_id or default_worker_id()
        self._monotonic = monotonic
        self._rand = rand

    # -- one poll ----------------------------------------------------------------

    def run_once(self) -> BatchResult:
        """Claim one batch and publish it. Repository errors propagate.

        If a repository error propagates, rows still leased are re-claimed after
        their lease expires.
        """
        started = self._monotonic()
        records = sorted(
            self._repo.claim_batch(
                self.worker_id, self._settings.batch_size, self._settings.lease_seconds
            ),
            key=lambda r: r.sequence,
        )
        if not records:
            return BatchResult()

        # Local deadline before the DB-side lease expiry. ``started`` is taken
        # before the claim, so it is no later than the lease's start.
        deadline = started + self._settings.lease_seconds - self._publish_timeout
        counts = dict.fromkeys(Outcome, 0)
        blocked_signals: set[str] = set()
        deferred: list[UUID] = []

        for index, record in enumerate(records):
            if self._monotonic() >= deadline:
                remaining = records[index:]
                deferred.extend(r.event_id for r in remaining)
                logger.warning(
                    "lease nearly expired, releasing %d unpublished outbox events", len(remaining)
                )
                break
            if record.signal_id in blocked_signals:
                deferred.append(record.event_id)
                continue
            outcome = self._process(record)
            counts[outcome] += 1
            if outcome is Outcome.RETRY_SCHEDULED:
                # Later events of this signal must not overtake the failed one.
                blocked_signals.add(record.signal_id)

        if deferred:
            self._repo.release(deferred, self.worker_id)
        return BatchResult(
            claimed=len(records),
            published=counts[Outcome.PUBLISHED],
            retried=counts[Outcome.RETRY_SCHEDULED],
            failed=counts[Outcome.FAILED],
            deferred=len(deferred),
        )

    def _process(self, record: OutboxRecord) -> Outcome:
        log_ctx = {
            "event_id": str(record.event_id),
            "event_type": record.envelope.event_type,
            "signal_id": record.signal_id,
        }
        attempt = record.attempts + 1
        try:
            receipt = self._publisher.publish(record.envelope)
        except PermanentPublishError as exc:
            error = _describe(exc)
            self._repo.mark_failed(record.event_id, self.worker_id, attempt, error)
            logger.error("outbox event dead-lettered (permanent): %s", error, extra=log_ctx)
            return Outcome.FAILED
        except Exception as exc:  # noqa: BLE001 - TransientPublishError or an unexpected bug
            return self._retry_or_fail(record, attempt, exc, log_ctx)

        # Ack received: only now does the row leave the pending state.
        if not self._repo.mark_published(record.event_id, receipt):
            logger.info("outbox event already settled by another worker", extra=log_ctx)
        logger.debug(
            "outbox event published to %s[%d]@%d",
            receipt.topic,
            receipt.partition,
            receipt.offset,
            extra=log_ctx,
        )
        return Outcome.PUBLISHED

    def _retry_or_fail(
        self, record: OutboxRecord, attempt: int, exc: Exception, log_ctx: dict[str, str]
    ) -> Outcome:
        error = _describe(exc)
        if attempt >= self._settings.max_attempts:
            self._repo.mark_failed(record.event_id, self.worker_id, attempt, error)
            logger.error(
                "outbox event dead-lettered after %d attempts: %s", attempt, error, extra=log_ctx
            )
            return Outcome.FAILED
        delay = backoff_delay(
            attempt,
            self._settings.backoff_base_seconds,
            self._settings.backoff_max_seconds,
            self._rand,
        )
        self._repo.schedule_retry(record.event_id, self.worker_id, attempt, delay, error)
        log = logger.warning if getattr(exc, "retriable", False) else logger.exception
        log("outbox publish failed (attempt %d), retrying in %.1fs: %s", attempt, delay, error,
            extra=log_ctx)
        return Outcome.RETRY_SCHEDULED

    # -- loop --------------------------------------------------------------------

    def run_forever(self, stop: threading.Event) -> None:
        """Poll until ``stop`` is set. Survives repository and broker outages.

        A full batch means a backlog, so the next poll starts at once. Otherwise
        the worker waits ``poll_interval_seconds``. After an error it backs off
        exponentially, capped at ``backoff_max_seconds``.
        """
        consecutive_errors = 0
        logger.info("outbox publisher %s started", self.worker_id)
        while not stop.is_set():
            try:
                result = self.run_once()
            except Exception:  # noqa: BLE001 - keep the relay alive; rows are leased, not lost
                consecutive_errors += 1
                wait = backoff_delay(
                    consecutive_errors,
                    self._settings.poll_interval_seconds,
                    self._settings.backoff_max_seconds,
                    self._rand,
                )
                logger.exception("outbox poll failed, next poll in %.1fs", wait)
                stop.wait(wait)
                continue
            consecutive_errors = 0
            if result.claimed:
                logger.info(
                    "outbox batch: claimed=%d published=%d retried=%d failed=%d deferred=%d",
                    result.claimed, result.published, result.retried, result.failed,
                    result.deferred,
                )
            if result.claimed < self._settings.batch_size:
                stop.wait(self._settings.poll_interval_seconds)
        logger.info("outbox publisher %s stopped", self.worker_id)


def main() -> None:
    # Infrastructure is imported here so that importing this module never pulls in Kafka or Postgres.
    from core.config import KafkaSettings, OutboxSettings, PostgresSettings
    from messaging.kafka_producer import KafkaEventProducer
    from repositories.outbox_repository import PostgresOutboxRepository

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    kafka_settings = KafkaSettings.from_env()
    outbox_settings = OutboxSettings.from_env()
    repository = PostgresOutboxRepository(PostgresSettings.from_env())
    producer = KafkaEventProducer(kafka_settings)

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    try:
        if outbox_settings.create_schema:
            repository.create_schema()
        if kafka_settings.create_topic:
            producer.ensure_topic()
        OutboxPublisher(
            repository,
            producer,
            outbox_settings,
            publish_timeout_seconds=kafka_settings.max_publish_seconds,
        ).run_forever(stop)
    finally:
        producer.close()
        repository.close()


if __name__ == "__main__":
    main()
