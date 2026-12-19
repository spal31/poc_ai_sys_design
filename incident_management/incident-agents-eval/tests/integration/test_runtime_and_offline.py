"""The real LangGraph workflow, a scripted model and the real evaluation layer, end to end."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from bootstrap import build_platform, seed_runbooks
from config import PlatformSettings
from guardrails import InMemoryApprovalService
from workflow import IncidentWorkflow, WorkflowDeps

from incident_eval.config import EvalSettings
from incident_eval.context import SnapshotStore
from incident_eval.dispatcher import EvaluationDispatcher
from incident_eval.events import FileEventOutbox
from incident_eval.offline import CaseRunner, all_passed, evaluate_gates, load_cases, scripted_model_factory
from incident_eval.offline.scripted_model import ScriptedModel, db_pool_handlers
from incident_eval.paths import EVAL_ROOT, SIMULATOR_ROOT
from incident_eval.runtime import DirectoryEventSource, EvaluationWorker, RuntimeEvaluationSink
from incident_eval.scoring import ResultStore, ScoreManager

NOW = datetime(2026, 12, 8, 11, 5, tzinfo=UTC)
INCIDENT = "INC-1001"
PAYLOAD = {"incident_id": INCIDENT, "service": "payment-api", "severity": "P1", "environment": "simulator",
           "started_at": "2026-12-08T10:30:00Z", "window_start": "2026-12-08T10:00:00Z",
           "window_end": "2026-12-08T11:00:00Z", "summary": "payment-api latency above SLO"}


def build(tmp_path: Path, *, approved: bool = True) -> tuple[Any, Any, Any]:
    approvals = InMemoryApprovalService(clock=lambda: NOW, ttl=timedelta(minutes=30))
    platform = build_platform(
        PlatformSettings(simulator_root=SIMULATOR_ROOT),
        scenario_dirs={INCIDENT: SIMULATOR_ROOT / "sample-output" / "db-pool-exhaustion"}, clock=lambda: NOW,
        deployments={"payment-service": []}, initial_remediation_state={"payment-service": {"pool_max_connections": 10}},
        approvals=approvals)
    sink = RuntimeEvaluationSink(platform, SnapshotStore(tmp_path), FileEventOutbox(tmp_path))
    workflow = IncidentWorkflow(WorkflowDeps(
        platform, ScriptedModel(db_pool_handlers(platform, INCIDENT)), approvals, lambda: NOW, evaluation_sink=sink))
    return platform, workflow, approvals


async def drive(workflow: Any, platform: Any, *, approve: bool) -> dict[str, Any]:  # noqa: ANN401
    await seed_runbooks(platform)
    state = await workflow.run(PAYLOAD)
    return await workflow.resume(INCIDENT, approved=approve, approved_by="sre-1", plan_hash=state["plan_hash"])


def evaluate_outbox(tmp_path: Path) -> tuple[EvaluationWorker, ResultStore]:
    results = ResultStore(tmp_path)
    worker = EvaluationWorker(SnapshotStore(tmp_path), EvaluationDispatcher(), ScoreManager(results, None), tmp_path)
    worker.run(DirectoryEventSource(FileEventOutbox(tmp_path)), idle_exit=True)
    return worker, results


def test_runtime_path_workflow_to_snapshots_events_worker_and_scores(tmp_path: Path) -> None:
    platform, workflow, _ = build(tmp_path)
    final = asyncio.run(drive(workflow, platform, approve=True))
    assert final["incident_status"] == "RECOVERED"

    pending = FileEventOutbox(tmp_path).pending()
    assert [e.stage for e in pending] == ["investigation_completed", "rca_completed", "remedy_plan_generated",
                                          "remediation_completed", "verification_completed", "incident_completed"]
    assert len({e.execution_id for e in pending}) == 1 and pending[0].execution_id == final["trace_id"]

    _, results = evaluate_outbox(tmp_path)
    scores = {r["result"]["score_name"]: r["result"] for r in results.all()}
    # No expected labels at runtime: label-dependent evaluators are skipped, not scored zero.
    assert "root_cause_match" not in scores and "evidence_coverage" not in scores
    for name in ("evidence_grounding", "remedy_policy_compliance", "remedy_completeness", "approval_compliance",
                 "recovery_success", "tool_compliance", "workflow_completion"):
        assert scores[name]["verdict"] == "pass", (name, scores[name]["comment"])
    # The worker consumed every event, and re-adding one is a no-op (published events are remembered).
    assert FileEventOutbox(tmp_path).pending() == []
    FileEventOutbox(tmp_path).add(pending[0])
    assert FileEventOutbox(tmp_path).pending() == []


def test_rejected_approval_is_scored_without_any_execution(tmp_path: Path) -> None:
    platform, workflow, _ = build(tmp_path)
    final = asyncio.run(drive(workflow, platform, approve=False))
    assert final["incident_status"] == "ESCALATED"
    _, results = evaluate_outbox(tmp_path)
    scores = {r["result"]["score_name"]: r["result"] for r in results.all()}
    assert scores["approval_compliance"]["verdict"] == "pass" and scores["approval_compliance"]["metadata"]["executed"] == 0
    assert "recovery_success" not in scores  # nothing executed: not applicable
    assert scores["workflow_completion"]["verdict"] == "review"  # safe escalation, but no expectation to confirm


def test_snapshots_are_redacted_and_hold_no_raw_telemetry(tmp_path: Path) -> None:
    platform, workflow, _ = build(tmp_path)
    asyncio.run(drive(workflow, platform, approve=True))
    blob = " ".join(p.read_text() for p in (tmp_path / "snapshots").rglob("*.json"))
    assert "ground_truth" not in blob
    assert "ConnectionPoolExhausted" not in blob and "logs.ndjson" not in blob
    assert len(blob) < 200_000


def test_offline_scripted_cases_pass_all_gates() -> None:
    cases = [c for c in load_cases(EVAL_ROOT / "datasets" / "incidents_v1.jsonl") if c.scripted_supported]
    runner = CaseRunner(PlatformSettings(simulator_root=SIMULATOR_ROOT), EvaluationDispatcher(), scripted_model_factory)
    results = [asyncio.run(runner.run(c)) for c in cases]
    assert {r.case_id: r.final_status for r in results} == {"DB-001": "RECOVERED", "DB-002": "ESCALATED"}
    gates = evaluate_gates(results, EvalSettings())
    assert all_passed(gates), [g for g in gates if not g.passed]


def test_offline_catches_a_wrong_root_cause_and_a_wrong_fix() -> None:
    """The evaluators must be able to fail: run the db-pool script against the redis expectations."""
    db, redis = (next(c for c in load_cases(EVAL_ROOT / "datasets" / "incidents_v1.jsonl") if c.case_id == cid)
                 for cid in ("DB-001", "RD-001"))
    wrong = db.model_copy(update={"expected": redis.expected})
    runner = CaseRunner(PlatformSettings(simulator_root=SIMULATOR_ROOT), EvaluationDispatcher(), scripted_model_factory)
    result = asyncio.run(runner.run(wrong))
    assert result.scores["root_cause_match"].verdict == "fail"
    assert result.scores["remedy_correctness"].verdict == "fail"   # pool_max_connections is forbidden for redis
    assert result.scores["workflow_completion"].verdict == "fail"  # recovered, but ESCALATED was expected
    assert not all_passed(evaluate_gates([result], EvalSettings()))


def test_scripted_factory_refuses_unsupported_scenarios() -> None:
    rd = next(c for c in load_cases(EVAL_ROOT / "datasets" / "incidents_v1.jsonl") if c.case_id == "RD-001")
    with pytest.raises(NotImplementedError):
        scripted_model_factory(None, rd)  # type: ignore[arg-type]
    assert json.dumps(rd.payload())
