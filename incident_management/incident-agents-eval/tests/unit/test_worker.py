import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from incident_eval.context.store import SnapshotStore
from incident_eval.dispatcher import EvaluationDispatcher
from incident_eval.events.kafka import EventMessage
from incident_eval.runtime import EvaluationWorker, Outcome
from incident_eval.schemas import StageEvent
from incident_eval.scoring import ResultStore, ScoreManager
from tests.helpers import make_context


def build(tmp_path: Path, **kw: Any) -> tuple[EvaluationWorker, SnapshotStore, ResultStore]:
    snapshots, results = SnapshotStore(tmp_path), ResultStore(tmp_path)
    worker = EvaluationWorker(snapshots, EvaluationDispatcher(), ScoreManager(results, None), tmp_path,
                              backoff_seconds=0, sleep=lambda _: None, **kw)
    return worker, snapshots, results


def event_for(context, version: int, **over: Any) -> dict[str, Any]:
    event = StageEvent(event_id=f"{context.execution_id}:{context.stage}:v{version}", incident_id=context.incident_id,
                       execution_id=context.execution_id, trace_id=context.trace_id, stage=context.stage,
                       context_version=version, occurred_at=datetime(2026, 12, 19, tzinfo=UTC))
    return {**json.loads(event.model_dump_json()), **over}


def dlq(tmp_path: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in (tmp_path / "dlq").glob("*.json")] if (tmp_path / "dlq").exists() else []


def test_event_is_evaluated_and_results_are_persisted(tmp_path: Path) -> None:
    worker, snapshots, results = build(tmp_path)
    ctx = make_context("rca_completed", expected={"root_cause_terms": [["pool"]]}, rca={"root_cause": "pool exhausted"})
    version = snapshots.save(ctx)
    assert worker.handle(event_for(ctx, version)) is Outcome.EVALUATED
    assert [r["result"]["score_name"] for r in results.all()] == ["root_cause_match"]


def test_a_redelivered_event_is_a_no_op(tmp_path: Path) -> None:
    worker, snapshots, results = build(tmp_path)
    ctx = make_context("rca_completed", expected={"root_cause_terms": [["pool"]]}, rca={"root_cause": "pool"})
    raw = event_for(ctx, snapshots.save(ctx))
    worker.handle(raw)
    assert worker.handle(raw) is Outcome.DUPLICATE and len(results.all()) == 1


def test_poison_events_are_dead_lettered_not_raised(tmp_path: Path) -> None:
    worker, snapshots, _ = build(tmp_path)
    ctx = make_context("rca_completed")
    version = snapshots.save(ctx)
    good = event_for(ctx, version)
    for raw in (None, "garbage", {"event_id": "x"}, {**good, "stage": "../../etc"},
                {**good, "context_version": 99}, {**good, "trace_id": "someone-elses-trace"},
                {**good, "incident_id": "INC-OTHER"}):
        assert worker.handle(raw) is Outcome.DEAD_LETTERED
    assert {d["reason"] for d in dlq(tmp_path)} >= {"invalid_event", "snapshot_unavailable", "trace_id_mismatch"}


def test_transient_store_errors_are_retried_then_dead_lettered(tmp_path: Path) -> None:
    class Flaky:
        def __init__(self, failures: int) -> None:
            self.failures = failures

        def record(self, context, results) -> None:  # type: ignore[no-untyped-def]
            if self.failures:
                self.failures -= 1
                raise OSError("disk")

        def publish_pending(self) -> int:
            return 0

    snapshots = SnapshotStore(tmp_path)
    ctx = make_context("rca_completed")
    raw = event_for(ctx, snapshots.save(ctx))
    for failures, outcome in ((2, Outcome.EVALUATED), (3, Outcome.DEAD_LETTERED)):
        worker = EvaluationWorker(snapshots, EvaluationDispatcher(), Flaky(failures), tmp_path / str(failures),  # type: ignore[arg-type]
                                  max_attempts=3, sleep=lambda _: None)
        assert worker.handle(raw) is outcome


class ListSource:
    def __init__(self, raws: list[Any]) -> None:
        self.messages = [EventMessage(r, lambda i=i: self.acked.append(i)) for i, r in enumerate(raws)]
        self.acked: list[int] = []
        self.closed = False

    def poll(self, timeout_s: float) -> list[EventMessage]:
        return [self.messages.pop(0)] if self.messages else []

    def close(self) -> None:
        self.closed = True


def test_every_message_is_acked_after_handling_and_a_bad_one_does_not_stop_the_loop(tmp_path: Path) -> None:
    worker, snapshots, results = build(tmp_path)
    ctx = make_context("rca_completed", expected={"root_cause_terms": [["pool"]]}, rca={"root_cause": "pool"})
    source = ListSource([None, event_for(ctx, snapshots.save(ctx))])
    assert worker.run(source, idle_exit=True) == 2
    assert source.acked == [0, 1] and source.closed and len(results.all()) == 1
