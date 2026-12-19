from datetime import UTC, datetime
from pathlib import Path

import pytest

from incident_eval.context.store import SnapshotError, SnapshotStore
from incident_eval.events.outbox import FileEventOutbox, make_event_id, relay_pending
from incident_eval.schemas import EvaluationResult, StageEvent
from incident_eval.scoring import ResultStore, ScoreManager
from tests.helpers import make_context


def result(name: str = "tool_compliance", value: float = 1.0) -> EvaluationResult:
    return EvaluationResult(evaluator_name=name, score_name=name, value=value, verdict="pass", comment="c")


class FakePublisher:
    def __init__(self, fail: bool = False) -> None:
        self.fail, self.sent, self.flushes = fail, [], 0

    def publish(self, *, trace_id: str, score_id: str, result: EvaluationResult) -> None:
        if self.fail:
            raise ConnectionError("langfuse down")
        self.sent.append((trace_id, score_id, result.score_name))

    def flush(self) -> None:
        self.flushes += 1


# ----- score manager ----------------------------------------------------------------------------

def test_scores_publish_once_even_when_the_event_is_delivered_twice(tmp_path: Path) -> None:
    pub = FakePublisher()
    manager = ScoreManager(ResultStore(tmp_path), pub)
    ctx = make_context()
    manager.record(ctx, [result()])
    manager.record(ctx, [result()])  # redelivery
    assert len(pub.sent) == 1 and len(ResultStore(tmp_path).all()) == 1


def test_langfuse_outage_keeps_the_result_pending_and_retries_later(tmp_path: Path) -> None:
    store = ResultStore(tmp_path)
    ScoreManager(store, FakePublisher(fail=True)).record(make_context(), [result()])
    [record] = store.all()
    assert record["publication"] == "pending" and record["attempts"] == 1  # stored, not lost, no exception
    pub = FakePublisher()
    assert ScoreManager(store, pub).publish_pending() == 1
    assert store.all()[0]["publication"] == "published" and pub.flushes == 1


def test_without_a_langfuse_trace_scores_stay_local(tmp_path: Path) -> None:
    pub = FakePublisher()
    ScoreManager(ResultStore(tmp_path), pub).record(make_context(trace_id=""), [result()])
    assert pub.sent == [] and ResultStore(tmp_path).all()[0]["publication"] == "local_only"


def test_a_new_evaluator_version_is_a_new_result(tmp_path: Path) -> None:
    manager = ScoreManager(ResultStore(tmp_path), None)
    manager.record(make_context(), [result()])
    v2 = result().model_copy(update={"evaluator_version": "2.0.0"})
    manager.record(make_context(), [v2])
    assert len(ResultStore(tmp_path).all()) == 2


# ----- snapshots --------------------------------------------------------------------------------

def test_snapshots_are_versioned_and_never_overwritten(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    ctx = make_context()
    assert store.save(ctx) == 1 and store.save(ctx) == 2
    loaded = store.load(incident_id="INC-1", execution_id="exec-1", stage="incident_completed", version=1)
    assert loaded == ctx


@pytest.mark.parametrize("bad", ["../evil", "a/b", "..", "", "a" * 200, "a\\b"])
def test_snapshot_identifiers_cannot_traverse(tmp_path: Path, bad: str) -> None:
    with pytest.raises(SnapshotError):
        SnapshotStore(tmp_path).load(incident_id=bad, execution_id="e", stage="rca_completed", version=1)
    with pytest.raises(SnapshotError):
        SnapshotStore(tmp_path).load(incident_id="INC-1", execution_id="e", stage=bad, version=1)


def test_missing_snapshot_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(SnapshotError):
        SnapshotStore(tmp_path).load(incident_id="INC-1", execution_id="e", stage="rca_completed", version=9)


# ----- outbox -----------------------------------------------------------------------------------

def event(n: int) -> StageEvent:
    return StageEvent(event_id=make_event_id("exec-1", f"stage_{'a' * n}", 1), incident_id="INC-1",
                      execution_id="exec-1", stage="rca_completed", context_version=1,
                      occurred_at=datetime(2026, 12, 19, tzinfo=UTC))


class FakeBroker:
    def __init__(self, fail_on: int | None = None) -> None:
        self.sent, self.fail_on = [], fail_on

    def publish(self, e: StageEvent) -> None:
        if self.fail_on == len(self.sent):
            raise ConnectionError
        self.sent.append(e.event_id)

    def close(self) -> None: ...


def test_relay_publishes_in_order_and_marks_sent(tmp_path: Path) -> None:
    outbox = FileEventOutbox(tmp_path)
    for n in (1, 2, 3):
        outbox.add(event(n))
    broker = FakeBroker()
    assert relay_pending(outbox, broker) == 3 and outbox.pending() == []


def test_relay_stops_at_the_first_failure_and_keeps_the_rest_pending(tmp_path: Path) -> None:
    outbox = FileEventOutbox(tmp_path)
    for n in (1, 2, 3):
        outbox.add(event(n))
    errors: list[str] = []
    assert relay_pending(outbox, FakeBroker(fail_on=1), on_error=lambda eid, _: errors.append(eid)) == 1
    assert len(outbox.pending()) == 2 and len(errors) == 1


def test_adding_the_same_event_twice_does_not_duplicate_it(tmp_path: Path) -> None:
    outbox = FileEventOutbox(tmp_path)
    outbox.add(event(1))
    outbox.add(event(1))
    assert len(outbox.pending()) == 1
