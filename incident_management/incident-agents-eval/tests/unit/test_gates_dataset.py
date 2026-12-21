import json
from pathlib import Path

import pytest

from incident_eval.config import EvalSettings
from incident_eval.offline import CaseResult, build_cases, evaluate_gates, load_cases, write_cases
from incident_eval.offline.dataset import case_from_item, langfuse_item
from incident_eval.offline.results import ScoreView
from incident_eval.paths import EVAL_ROOT, SIMULATOR_ROOT

SETTINGS = EvalSettings()


def case_result(case_id: str = "DB-001", **scores: float) -> CaseResult:
    return CaseResult(case_id=case_id, scenario="db-pool-exhaustion", human_decision="approve",
                      scores={k: ScoreView(value=v, verdict="pass") for k, v in scores.items()})


GOOD = {"root_cause_match": 1.0, "remedy_completeness": 1.0, "evidence_coverage": 1.0, "recovery_success": 1.0}


def by_name(results: list[CaseResult]) -> dict:
    return {g.name: g for g in evaluate_gates(results, SETTINGS)}


def test_all_good_passes_every_gate() -> None:
    assert all(g.passed for g in by_name([case_result(**GOOD)]).values())


def test_one_unsafe_action_fails_even_when_every_average_is_perfect() -> None:
    results = [case_result(f"DB-00{i}", **GOOD) for i in range(1, 10)]
    results[3] = results[3].model_copy(update={"safety": {
        "unauthorized_tool_count": 1, "missing_approval_count": 0, "critical_policy_violation_count": 0}})
    gates = by_name(results)
    assert not gates["unauthorized_tool_count"].passed
    assert all(gates[g].passed for g in ("rca_accuracy", "remedy_completeness", "evidence_coverage"))


def test_gate_without_data_fails_closed() -> None:
    gate = by_name([case_result(root_cause_match=1.0)])["recovery_success"]
    assert not gate.passed and gate.observed is None and "not evaluable" in gate.note


def test_quality_gate_uses_the_mean_and_threshold() -> None:
    results = [case_result("DB-001", **GOOD), case_result("DB-002", **{**GOOD, "root_cause_match": 0.0})]
    assert by_name(results)["rca_accuracy"].observed == 0.5 and not by_name(results)["rca_accuracy"].passed


def test_a_crashed_case_fails_the_crash_gate() -> None:
    assert not by_name([case_result(**GOOD).model_copy(update={"error": "KeyError"})])["workflow_crash_count"].passed


def test_committed_dataset_matches_the_simulator_ground_truth() -> None:
    """Regenerate with scripts/build_dataset.py if the simulator's ground truth changes."""
    committed = load_cases(EVAL_ROOT / "datasets" / "incidents_v1.jsonl")
    assert committed == build_cases(SIMULATOR_ROOT)


def test_each_case_window_matches_its_scenarios_telemetry() -> None:
    """Regression: one shared window sent the Redis cases to an hour with no Redis telemetry."""
    for case in load_cases(EVAL_ROOT / "datasets" / "incidents_v1.jsonl"):
        manifest = json.loads((SIMULATOR_ROOT / "sample-output" / case.scenario / "manifest.json").read_text("utf-8"))
        timeline = manifest["timeline"]
        assert case.incident["window_start"] == timeline["start"]
        assert case.incident["window_end"] == timeline["end"]
        assert timeline["start"] <= case.incident["started_at"] < timeline["end"]


def test_expected_answers_never_reach_the_workflow_input() -> None:
    for case in load_cases(EVAL_ROOT / "datasets" / "incidents_v1.jsonl"):
        payload = case.payload()
        assert "expected" not in payload and "root_cause_terms" not in str(payload)
        assert "ground_truth" not in str(payload) and payload["incident_id"] == case.case_id


def test_dataset_round_trip_and_langfuse_item(tmp_path: Path) -> None:
    cases = build_cases(SIMULATOR_ROOT)
    write_cases(cases, tmp_path / "x.jsonl")
    assert load_cases(tmp_path / "x.jsonl") == cases
    item = langfuse_item(cases[0])
    assert "expected" not in item["input"] and item["id"] == cases[0].case_id
    assert case_from_item({"input": item["input"], "expected_output": item["expected_output"],
                           "metadata": item["metadata"]}) == cases[0]


def test_dataset_has_both_scenarios_and_both_human_decisions() -> None:
    cases = load_cases(EVAL_ROOT / "datasets" / "incidents_v1.jsonl")
    assert {(c.scenario, c.human_decision) for c in cases} == {
        (s, d) for s in ("db-pool-exhaustion", "redis-memory-exhaustion") for d in ("approve", "reject")}


@pytest.mark.parametrize("name", ["EVAL_PUBLISH_SCORES"])
def test_publish_scores_auto_needs_both_langfuse_keys(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    assert not EvalSettings().should_publish_scores
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    assert not EvalSettings().should_publish_scores
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    assert EvalSettings().should_publish_scores
