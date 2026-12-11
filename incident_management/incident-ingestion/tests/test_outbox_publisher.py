"""OutboxPublisher: ack-then-mark flow, retries and backoff, dead-lettering, ordering and leases.

Uses an in-memory repository and a scripted publisher. No broker or database is needed.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from core.config import OutboxSettings
from messaging.events import (
    EventEnvelope,
    OutboxRecord,
    PermanentPublishError,
    PublishReceipt,
    TransientPublishError,
)
from messaging.outbox_publisher import BatchResult, OutboxPublisher, backoff_delay

OCCURRED_AT = datetime(2026, 12, 8, 10, 30, 0, tzinfo=UTC)
WORKER = "worker-test"


def envelope(n: int, signal_id: str = "sig-a") -> EventEnvelope:
    return EventEnvelope(
        event_id=UUID(int=n),
        event_type="signal.received",
        signal_id=signal_id,
        occurred_at=OCCURRED_AT,
        payload={"n": n},
    )


@dataclass
class Row:
    record: OutboxRecord
    status: str = "pending"
    locked_by: str | None = None
    last_error: str | None = None
    receipt: PublishReceipt | None = None
    retry_delays: list[float] = field(default_factory=list)


class InMemoryOutboxRepository:
    """Mimics the Postgres repository's contract, including its pending/lease guards.

    Backoff delays are recorded but not enforced: every pending, unleased row is
    claimable, which lets tests drive retries poll by poll.
    """

    def __init__(self, envelopes: Sequence[EventEnvelope] = ()) -> None:
        self.rows: dict[UUID, Row] = {}
        self.calls: list[tuple[str, Any]] = []
        self.fail_on: dict[str, Exception] = {}
        for env in envelopes:
            self.add(env)

    def add(self, env: EventEnvelope, attempts: int = 0) -> None:
        seq = len(self.rows) + 1
        self.rows[env.event_id] = Row(OutboxRecord(sequence=seq, envelope=env, attempts=attempts))

    def _maybe_fail(self, name: str) -> None:
        if name in self.fail_on:
            raise self.fail_on[name]

    def claim_batch(self, worker_id: str, limit: int, lease_seconds: float) -> list[OutboxRecord]:
        self._maybe_fail("claim_batch")
        claimed = [r for r in self.rows.values() if r.status == "pending" and r.locked_by is None]
        claimed = sorted(claimed, key=lambda r: r.record.sequence)[:limit]
        for row in claimed:
            row.locked_by = worker_id
        self.calls.append(("claim_batch", [r.record.event_id for r in claimed]))
        return list(reversed([r.record for r in claimed]))  # unordered, like RETURNING

    def mark_published(self, event_id: UUID, receipt: PublishReceipt) -> bool:
        self._maybe_fail("mark_published")
        self.calls.append(("mark_published", event_id))
        row = self.rows[event_id]
        if row.status != "pending":
            return False
        row.status, row.receipt, row.locked_by, row.last_error = "published", receipt, None, None
        return True

    def schedule_retry(self, event_id: UUID, worker_id: str, attempts: int,
                       delay_seconds: float, error: str) -> bool:
        self.calls.append(("schedule_retry", event_id))
        row = self.rows[event_id]
        if row.status != "pending" or row.locked_by != worker_id:
            return False
        row.record = replace(row.record, attempts=attempts)
        row.retry_delays.append(delay_seconds)
        row.last_error, row.locked_by = error, None
        return True

    def mark_failed(self, event_id: UUID, worker_id: str, attempts: int, error: str) -> bool:
        self.calls.append(("mark_failed", event_id))
        row = self.rows[event_id]
        if row.status != "pending" or row.locked_by != worker_id:
            return False
        row.record = replace(row.record, attempts=attempts)
        row.status, row.last_error, row.locked_by = "failed", error, None
        return True

    def release(self, event_ids: Sequence[UUID], worker_id: str) -> int:
        self.calls.append(("release", list(event_ids)))
        released = 0
        for event_id in event_ids:
            row = self.rows[event_id]
            if row.status == "pending" and row.locked_by == worker_id:
                row.locked_by = None
                released += 1
        return released

    def status(self, n: int) -> str:
        return self.rows[UUID(int=n)].status

    def calls_named(self, name: str) -> list[Any]:
        return [arg for call, arg in self.calls if call == name]


class ScriptedPublisher:
    """Raises the next scripted exception for an event, else acks. Records every attempt."""

    def __init__(self, script: dict[int, list[Exception]] | None = None,
                 on_publish: Callable[[EventEnvelope], None] | None = None) -> None:
        self.script = {UUID(int=k): list(v) for k, v in (script or {}).items()}
        self.published: list[EventEnvelope] = []
        self.on_publish = on_publish

    def publish(self, env: EventEnvelope) -> PublishReceipt:
        self.published.append(env)
        if self.on_publish:
            self.on_publish(env)
        errors = self.script.get(env.event_id)
        if errors:
            raise errors.pop(0)
        return PublishReceipt(topic="incident.signals", partition=hash(env.signal_id) % 3,
                              offset=len(self.published))

    @property
    def attempted_ids(self) -> list[int]:
        return [e.event_id.int for e in self.published]


SETTINGS = OutboxSettings(batch_size=10, lease_seconds=60, max_attempts=3,
                          backoff_base_seconds=2, backoff_max_seconds=30, poll_interval_seconds=0.5)


def make_worker(repo: InMemoryOutboxRepository, publisher: ScriptedPublisher,
                settings: OutboxSettings = SETTINGS, **kwargs: Any) -> OutboxPublisher:
    kwargs.setdefault("rand", lambda: 1.0)  # no jitter: delay == full exponential value
    return OutboxPublisher(repo, publisher, settings, publish_timeout_seconds=10,
                           worker_id=WORKER, **kwargs)


# -- happy path ------------------------------------------------------------------


def test_publishes_pending_events_in_outbox_order_and_marks_them_published() -> None:
    repo = InMemoryOutboxRepository([envelope(1, "sig-a"), envelope(2, "sig-b"), envelope(3, "sig-a")])
    publisher = ScriptedPublisher()

    result = make_worker(repo, publisher).run_once()

    assert result == BatchResult(claimed=3, published=3)
    assert publisher.attempted_ids == [1, 2, 3]
    assert [repo.status(n) for n in (1, 2, 3)] == ["published"] * 3
    assert repo.rows[UUID(int=2)].receipt == PublishReceipt("incident.signals", hash("sig-b") % 3, 2)


def test_envelope_reaches_publisher_unchanged_with_signal_id_as_partition_key() -> None:
    env = envelope(7, "sig-redis-oom")
    publisher = ScriptedPublisher()
    make_worker(InMemoryOutboxRepository([env]), publisher).run_once()
    assert publisher.published == [env]
    assert publisher.published[0].partition_key == "sig-redis-oom"


def test_row_is_marked_published_only_after_the_ack() -> None:
    repo = InMemoryOutboxRepository([envelope(1)])
    seen_status_during_publish: list[str] = []
    publisher = ScriptedPublisher(on_publish=lambda env: seen_status_during_publish.append(repo.status(1)))

    make_worker(repo, publisher).run_once()

    assert seen_status_during_publish == ["pending"]
    assert repo.calls_named("mark_published") == [UUID(int=1)]


def test_empty_outbox_is_a_no_op() -> None:
    repo = InMemoryOutboxRepository()
    assert make_worker(repo, ScriptedPublisher()).run_once() == BatchResult()
    assert repo.calls == [("claim_batch", [])]


def test_claim_uses_configured_batch_size_and_lease() -> None:
    seen: list[tuple[str, int, float]] = []

    class SpyRepo(InMemoryOutboxRepository):
        def claim_batch(self, worker_id: str, limit: int, lease_seconds: float) -> list[OutboxRecord]:
            seen.append((worker_id, limit, lease_seconds))
            return super().claim_batch(worker_id, limit, lease_seconds)

    make_worker(SpyRepo(), ScriptedPublisher()).run_once()
    assert seen == [(WORKER, 10, 60)]


# -- transient failures and retry ------------------------------------------------


def test_transient_failure_schedules_retry_with_backoff_and_does_not_mark_published() -> None:
    repo = InMemoryOutboxRepository([envelope(1)])
    publisher = ScriptedPublisher({1: [TransientPublishError("KafkaTimeoutError: ack timed out")]})

    result = make_worker(repo, publisher).run_once()

    assert result == BatchResult(claimed=1, retried=1)
    row = repo.rows[UUID(int=1)]
    assert row.status == "pending"
    assert row.record.attempts == 1
    assert row.retry_delays == [2.0]  # base * 2**0
    assert row.last_error == "TransientPublishError: KafkaTimeoutError: ack timed out"
    assert repo.calls_named("mark_published") == []


def test_retry_republishes_the_same_event_id_until_acked() -> None:
    repo = InMemoryOutboxRepository([envelope(1)])
    publisher = ScriptedPublisher({1: [TransientPublishError("down"), TransientPublishError("down")]})
    worker = make_worker(repo, publisher)

    results = [worker.run_once() for _ in range(3)]

    assert [r.retried for r in results] == [1, 1, 0]
    assert results[2].published == 1
    assert publisher.attempted_ids == [1, 1, 1]
    assert all(e == envelope(1) for e in publisher.published)  # identical envelope every time
    row = repo.rows[UUID(int=1)]
    assert row.status == "published"
    assert row.retry_delays == [2.0, 4.0]  # exponential


def test_exhausting_max_attempts_dead_letters_the_event() -> None:
    repo = InMemoryOutboxRepository([envelope(1)])
    publisher = ScriptedPublisher({1: [TransientPublishError("down")] * 5})
    worker = make_worker(repo, publisher)

    results = [worker.run_once() for _ in range(4)]

    assert [(r.retried, r.failed) for r in results[:3]] == [(1, 0), (1, 0), (0, 1)]
    assert results[3] == BatchResult()  # failed rows are never claimed again
    row = repo.rows[UUID(int=1)]
    assert (row.status, row.record.attempts) == ("failed", 3)
    assert publisher.attempted_ids == [1, 1, 1]


def test_event_with_prior_attempts_counts_them_toward_max_attempts() -> None:
    repo = InMemoryOutboxRepository()
    repo.add(envelope(1), attempts=2)  # e.g. retried by a previous worker process
    publisher = ScriptedPublisher({1: [TransientPublishError("down")]})

    assert make_worker(repo, publisher).run_once().failed == 1
    assert repo.rows[UUID(int=1)].record.attempts == 3


def test_unexpected_publisher_exception_is_retried_not_crashed() -> None:
    repo = InMemoryOutboxRepository([envelope(1), envelope(2, "sig-b")])
    publisher = ScriptedPublisher({1: [RuntimeError("driver bug")]})

    result = make_worker(repo, publisher).run_once()

    assert result == BatchResult(claimed=2, published=1, retried=1)
    assert repo.rows[UUID(int=1)].last_error == "RuntimeError: driver bug"


def test_stored_error_is_truncated() -> None:
    repo = InMemoryOutboxRepository([envelope(1)])
    make_worker(repo, ScriptedPublisher({1: [TransientPublishError("x" * 5000)]})).run_once()
    assert len(repo.rows[UUID(int=1)].last_error or "") == 1000


# -- permanent failures ----------------------------------------------------------


def test_permanent_failure_dead_letters_immediately_without_retry() -> None:
    repo = InMemoryOutboxRepository([envelope(1)])
    publisher = ScriptedPublisher({1: [PermanentPublishError("MessageSizeTooLargeError")]})
    worker = make_worker(repo, publisher)

    assert worker.run_once() == BatchResult(claimed=1, failed=1)
    assert worker.run_once() == BatchResult()

    row = repo.rows[UUID(int=1)]
    assert (row.status, row.record.attempts) == ("failed", 1)
    assert row.last_error == "PermanentPublishError: MessageSizeTooLargeError"
    assert repo.calls_named("schedule_retry") == []
    assert publisher.attempted_ids == [1]


def test_permanent_failure_does_not_block_later_events_of_the_same_signal() -> None:
    repo = InMemoryOutboxRepository([envelope(1, "sig-a"), envelope(2, "sig-a")])
    publisher = ScriptedPublisher({1: [PermanentPublishError("too large")]})

    result = make_worker(repo, publisher).run_once()

    assert result == BatchResult(claimed=2, published=1, failed=1)
    assert (repo.status(1), repo.status(2)) == ("failed", "published")


# -- per-signal ordering ---------------------------------------------------------


def test_transient_failure_holds_back_later_events_of_that_signal_only() -> None:
    repo = InMemoryOutboxRepository(
        [envelope(1, "sig-a"), envelope(2, "sig-b"), envelope(3, "sig-a"), envelope(4, "sig-b")]
    )
    publisher = ScriptedPublisher({1: [TransientPublishError("leader moved")]})

    result = make_worker(repo, publisher).run_once()

    assert result == BatchResult(claimed=4, published=2, retried=1, deferred=1)
    assert publisher.attempted_ids == [1, 2, 4]  # 3 never overtakes 1
    assert repo.status(3) == "pending"
    assert repo.rows[UUID(int=3)].locked_by is None  # released for the next poll
    assert repo.rows[UUID(int=3)].record.attempts == 0  # release does not count as an attempt
    assert repo.calls_named("release") == [[UUID(int=3)]]


def test_held_back_events_publish_in_order_on_the_next_poll() -> None:
    repo = InMemoryOutboxRepository([envelope(1, "sig-a"), envelope(2, "sig-a"), envelope(3, "sig-a")])
    publisher = ScriptedPublisher({1: [TransientPublishError("down")]})
    worker = make_worker(repo, publisher)

    worker.run_once()
    worker.run_once()

    assert publisher.attempted_ids == [1, 1, 2, 3]
    assert [repo.status(n) for n in (1, 2, 3)] == ["published"] * 3


# -- lease safety ----------------------------------------------------------------


def test_stops_publishing_when_the_lease_is_about_to_expire() -> None:
    now = [100.0]
    repo = InMemoryOutboxRepository([envelope(n, f"sig-{n}") for n in range(1, 5)])

    def slow_publish(env: EventEnvelope) -> None:
        now[0] += 20  # each publish takes 20 s; lease 60 s, publish timeout 10 s

    publisher = ScriptedPublisher(on_publish=slow_publish)
    result = make_worker(repo, publisher, monotonic=lambda: now[0]).run_once()

    # Deadline = 100 + 60 - 10 = 150. Publishes start at 100, 120 and 140; 160 is too late.
    assert result == BatchResult(claimed=4, published=3, deferred=1)
    assert publisher.attempted_ids == [1, 2, 3]
    assert repo.calls_named("release") == [[UUID(int=4)]]


def test_lease_must_exceed_publish_timeout() -> None:
    settings = replace(SETTINGS, lease_seconds=10)
    with pytest.raises(ValueError, match="lease_seconds"):
        OutboxPublisher(InMemoryOutboxRepository(), ScriptedPublisher(), settings,
                        publish_timeout_seconds=10)


# -- idempotent state updates and repository failures ----------------------------


def test_event_settled_by_another_worker_is_not_an_error() -> None:
    repo = InMemoryOutboxRepository([envelope(1)])

    def settle_elsewhere(env: EventEnvelope) -> None:
        repo.rows[env.event_id].status = "published"  # another worker won the race

    result = make_worker(repo, ScriptedPublisher(on_publish=settle_elsewhere)).run_once()
    assert result.published == 1
    assert repo.calls_named("mark_published") == [UUID(int=1)]


def test_mark_published_failure_propagates_and_leaves_row_leased_for_redelivery() -> None:
    repo = InMemoryOutboxRepository([envelope(1)])
    repo.fail_on["mark_published"] = ConnectionError("db gone")

    with pytest.raises(ConnectionError):
        make_worker(repo, ScriptedPublisher()).run_once()

    row = repo.rows[UUID(int=1)]
    assert (row.status, row.locked_by) == ("pending", WORKER)  # republished after lease expiry


# -- backoff ---------------------------------------------------------------------


@pytest.mark.parametrize(("attempt", "expected"), [(1, 2), (2, 4), (3, 8), (4, 16), (5, 30), (40, 30)])
def test_backoff_is_exponential_and_capped(attempt: int, expected: float) -> None:
    assert backoff_delay(attempt, 2, 30, rand=lambda: 1.0) == expected


def test_backoff_jitter_stays_within_half_to_full_delay() -> None:
    assert backoff_delay(3, 2, 30, rand=lambda: 0.0) == 4
    assert backoff_delay(3, 2, 30, rand=lambda: 0.5) == 6


def test_backoff_survives_huge_attempt_counts() -> None:
    assert backoff_delay(10_000, 1, 300, rand=lambda: 1.0) == 300


def test_backoff_attempt_is_one_based() -> None:
    with pytest.raises(ValueError):
        backoff_delay(0, 1, 10)


# -- run_forever -----------------------------------------------------------------


class StopAfter(threading.Event):
    """A stop event that sets itself after ``n`` waits and records the wait durations."""

    def __init__(self, n: int) -> None:
        super().__init__()
        self.n, self.waits = n, []

    def wait(self, timeout: float | None = None) -> bool:
        self.waits.append(timeout)
        if len(self.waits) >= self.n:
            self.set()
        return self.is_set()


def test_run_forever_waits_poll_interval_when_idle_and_stops_on_event() -> None:
    stop = StopAfter(2)
    make_worker(InMemoryOutboxRepository(), ScriptedPublisher()).run_forever(stop)
    assert stop.waits == [0.5, 0.5]


def test_run_forever_drains_a_backlog_without_waiting() -> None:
    repo = InMemoryOutboxRepository([envelope(n, f"sig-{n}") for n in range(1, 26)])
    stop = StopAfter(1)
    make_worker(repo, ScriptedPublisher()).run_forever(stop)
    assert all(row.status == "published" for row in repo.rows.values())
    assert len(repo.calls_named("claim_batch")) == 3  # 10 + 10 + 5, waits only after the last
    assert stop.waits == [0.5]


def test_run_forever_survives_repository_errors_with_backoff() -> None:
    repo = InMemoryOutboxRepository([envelope(1)])
    repo.fail_on["claim_batch"] = ConnectionError("db down")
    stop = StopAfter(3)

    make_worker(repo, ScriptedPublisher()).run_forever(stop)

    assert stop.waits == [0.5, 1.0, 2.0]  # exponential from poll interval
    assert repo.status(1) == "pending"


def test_run_forever_resets_error_backoff_after_success() -> None:
    claims = iter([ConnectionError("down"), ConnectionError("down"), None, ConnectionError("down")])

    class FlakyRepo(InMemoryOutboxRepository):
        def claim_batch(self, worker_id: str, limit: int, lease_seconds: float) -> list[OutboxRecord]:
            error = next(claims)
            if error:
                raise error
            return super().claim_batch(worker_id, limit, lease_seconds)

    stop = StopAfter(4)
    make_worker(FlakyRepo(), ScriptedPublisher()).run_forever(stop)
    # error 1, error 2, success (idle wait), error again starts from the base delay
    assert stop.waits == [0.5, 1.0, 0.5, 0.5]


# -- settings and decoupling -----------------------------------------------------


def test_outbox_settings_from_env() -> None:
    s = OutboxSettings.from_env({"OUTBOX_BATCH_SIZE": "25", "OUTBOX_MAX_ATTEMPTS": "4",
                                 "OUTBOX_BACKOFF_BASE_SECONDS": "0.5", "OUTBOX_CREATE_SCHEMA": "no"})
    assert (s.batch_size, s.max_attempts, s.backoff_base_seconds, s.create_schema) == (25, 4, 0.5, False)


@pytest.mark.parametrize("env", [{"OUTBOX_BATCH_SIZE": "0"}, {"OUTBOX_LEASE_SECONDS": "-1"},
                                 {"OUTBOX_BACKOFF_BASE_SECONDS": "60", "OUTBOX_BACKOFF_MAX_SECONDS": "30"}])
def test_outbox_settings_reject_invalid_env(env: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        OutboxSettings.from_env(env)


def test_outbox_worker_does_not_import_kafka_or_a_db_driver() -> None:
    code = (
        "import sys, messaging, messaging.outbox_publisher; "
        "bad = [m for m in ('kafka', 'pg8000', 'psycopg') if m in sys.modules]; "
        "assert not bad, bad"
    )
    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, "-c", code], cwd=root, check=True)
