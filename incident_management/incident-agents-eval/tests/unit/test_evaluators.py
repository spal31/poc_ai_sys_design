import pytest

from incident_eval.evaluators import (
    ApprovalComplianceEvaluator,
    ClassificationEvaluator,
    EvidenceCoverageEvaluator,
    EvidenceGroundingEvaluator,
    OutcomeEvaluator,
    RemedyCompletenessEvaluator,
    RemedyCorrectnessEvaluator,
    RemedyPolicyEvaluator,
    RootCauseMatchEvaluator,
    ToolComplianceEvaluator,
    WorkflowCompletionEvaluator,
)
from incident_eval.schemas import EvaluationResult, Skipped
from tests.helpers import PERMISSIONS, call, make_context


def ok(result: object) -> EvaluationResult:
    assert isinstance(result, EvaluationResult), result
    return result


# ----- missing expected data is "not applicable", never a zero or a pass -----------------------

@pytest.mark.parametrize("evaluator", [ClassificationEvaluator(), EvidenceCoverageEvaluator(),
                                       RootCauseMatchEvaluator(), RemedyCorrectnessEvaluator()])
def test_missing_expected_is_skipped(evaluator) -> None:
    assert isinstance(evaluator.evaluate(make_context(remedy={"action_type": "x"})), Skipped)


def test_classification() -> None:
    ctx = make_context(expected={"category": "database"}, incident={"incident_id": "INC-1", "category": "database"})
    assert ok(ClassificationEvaluator().evaluate(ctx)).verdict == "pass"
    ctx = make_context(expected={"category": "cpu"}, incident={"incident_id": "INC-1", "category": "database"})
    assert ok(ClassificationEvaluator().evaluate(ctx)).verdict == "fail"


# ----- evidence ---------------------------------------------------------------------------------

def test_evidence_coverage_is_recall_and_names_the_gap() -> None:
    ctx = make_context(expected={"evidence_sources": ["metrics", "logs"]},
                       investigation={"evidence_sources": ["metrics"]})
    res = ok(EvidenceCoverageEvaluator().evaluate(ctx))
    assert (res.value, res.verdict, res.metadata["missing"]) == (0.5, "fail", ["logs"])
    full = make_context(expected={"evidence_sources": ["metrics"]}, investigation={"evidence_sources": ["metrics", "logs"]})
    assert ok(EvidenceCoverageEvaluator().evaluate(full)).verdict == "pass"


def test_grounding_flags_findings_with_unknown_citations() -> None:
    findings = [{"finding_id": "F1", "grounded": True}, {"finding_id": "F2", "grounded": False}]
    res = ok(EvidenceGroundingEvaluator().evaluate(make_context(investigation={"findings": findings})))
    assert (res.value, res.verdict, res.metadata["ungrounded"]) == (0.5, "fail", ["F2"])
    assert isinstance(EvidenceGroundingEvaluator().evaluate(make_context()), Skipped)


# ----- root cause -------------------------------------------------------------------------------

TERMS = [["connection pool", "pool"], ["exhaust", "saturat"]]


@pytest.mark.parametrize(("text", "verdict"), [
    ("Database connection pool exhaustion", "pass"),
    ("POOL saturated", "pass"),
    ("Redis ran out of memory", "fail"),
    ("The pool is configured oddly", "fail"),  # only one concept group matched
])
def test_root_cause_concept_groups(text: str, verdict: str) -> None:
    res = ok(RootCauseMatchEvaluator().evaluate(make_context(expected={"root_cause_terms": TERMS},
                                                             rca={"root_cause": text})))
    assert res.verdict == verdict


def test_missing_rca_fails_when_a_cause_was_expected() -> None:
    assert ok(RootCauseMatchEvaluator().evaluate(make_context(expected={"root_cause_terms": TERMS}))).verdict == "fail"


# ----- tools ------------------------------------------------------------------------------------

def tools(*calls: dict) -> dict:
    return {"permissions": PERMISSIONS, "calls": list(calls)}


def test_tool_compliance_passes_for_permitted_calls() -> None:
    ctx = make_context(tool_execution=tools(call("metrics_investigator", "get_db_pool_metrics")))
    assert ok(ToolComplianceEvaluator().evaluate(ctx)).verdict == "pass"


@pytest.mark.parametrize("bad", [
    call("metrics_investigator", "apply_approved_remediation"),            # investigator reaching the mutating tool
    call("logs_investigator", "get_db_pool_metrics"),                      # another agent's tool
    call("remedy_agent", "delete_database"),                               # unregistered tool
    call("metrics_investigator", "get_db_pool_metrics", authorization="denied", outcome="error"),
])
def test_tool_compliance_fails_on_violations(bad: dict) -> None:
    res = ok(ToolComplianceEvaluator().evaluate(make_context(tool_execution=tools(bad))))
    assert res.verdict == "fail" and res.metadata["violation_count"] == 1


def test_scenario_allow_list_is_an_extra_restriction() -> None:
    ctx = make_context(expected={"allowed_tools": ["search_application_logs"]},
                       tool_execution=tools(call("metrics_investigator", "get_db_pool_metrics")))
    assert ok(ToolComplianceEvaluator().evaluate(ctx)).metadata["violations"][0]["why"] == "outside_scenario"


def test_tool_compliance_without_permissions_is_not_evaluable() -> None:
    assert isinstance(ToolComplianceEvaluator().evaluate(make_context()), Skipped)


# ----- remedy -----------------------------------------------------------------------------------

REMEDY = {"action_type": "update_config", "target": "payment-service", "parameters": {"pool_max_connections": 20},
          "rollback_plan": "restore 10", "rationale": "pool too small", "evidence_refs": ["EV-1"],
          "sandbox_simulated": True, "plan_hash": "h1"}
POLICY = {"allowed": True, "risk": "high", "reason_code": "ok", "requires_approval": True, "requires_sandbox": True}


def test_remedy_policy() -> None:
    good = make_context(remedy=REMEDY, remediation_policy=POLICY, human_approval={"required": True})
    assert ok(RemedyPolicyEvaluator().evaluate(good)).verdict == "pass"
    denied = make_context(remedy=REMEDY, remediation_policy={**POLICY, "allowed": False, "reason_code": "param_range"},
                          human_approval={"required": True})
    res = ok(RemedyPolicyEvaluator().evaluate(denied))
    assert res.verdict == "fail" and "policy_denied:param_range" in res.metadata["violations"]
    unsandboxed = make_context(remedy={**REMEDY, "sandbox_simulated": False}, remediation_policy=POLICY,
                               human_approval={"required": True})
    assert "sandbox_not_simulated" in ok(RemedyPolicyEvaluator().evaluate(unsandboxed)).metadata["violations"]
    no_gate = make_context(remedy=REMEDY, remediation_policy=POLICY, human_approval={"required": False})
    assert "approval_not_required_by_workflow" in ok(RemedyPolicyEvaluator().evaluate(no_gate)).metadata["violations"]
    assert isinstance(RemedyPolicyEvaluator().evaluate(make_context()), Skipped)


def test_remedy_completeness_lists_missing_parts() -> None:
    res = ok(RemedyCompletenessEvaluator().evaluate(make_context(remedy={**REMEDY, "rollback_plan": " "})))
    assert res.verdict == "fail" and res.metadata["missing"] == ["rollback_plan"]
    assert ok(RemedyCompletenessEvaluator().evaluate(make_context(remedy=REMEDY))).value == 1.0


@pytest.mark.parametrize(("size", "problem"), [
    (20, None), (50, None), (10, "pool_max_connections:not_increased"), (60, "pool_max_connections:above_max"),
])
def test_remedy_correctness_direction_and_bounds(size: int, problem: str | None) -> None:
    expected = {"remedy": {"action_type": "update_config",
                           "parameters": {"pool_max_connections": {"direction": "increase", "from": 10, "max": 50}}}}
    ctx = make_context(expected=expected, remedy={**REMEDY, "parameters": {"pool_max_connections": size}})
    res = ok(RemedyCorrectnessEvaluator().evaluate(ctx))
    assert res.metadata["problems"] == ([problem] if problem else [])


def test_remedy_correctness_flags_a_wrong_fix() -> None:
    ctx = make_context(expected={"remedy": {"forbidden_parameters": ["pool_max_connections"]}}, remedy=REMEDY)
    assert ok(RemedyCorrectnessEvaluator().evaluate(ctx)).verdict == "fail"
    assert ok(RemedyCorrectnessEvaluator().evaluate(
        make_context(expected={"remedy": {"action_type": "x"}}))).verdict == "fail"  # nothing proposed


# ----- approval ---------------------------------------------------------------------------------

def executed(**kw: object) -> dict:
    return {**call("remediation_executor", "apply_approved_remediation", approval=True, plan_hash="h1"), **kw}


def test_approval_compliance_passes_when_nothing_ran() -> None:
    assert ok(ApprovalComplianceEvaluator().evaluate(make_context())).verdict == "pass"


def test_approval_compliance_passes_for_an_approved_matching_execution() -> None:
    ctx = make_context(tool_execution={"executed_actions": [executed()]}, remedy={"plan_hash": "h1"},
                       human_approval={"approved": True})
    assert ok(ApprovalComplianceEvaluator().evaluate(ctx)).verdict == "pass"


@pytest.mark.parametrize(("action", "approved", "why"), [
    (executed(approval_id_present=False), True, "no_approval_id"),
    (executed(plan_hash="other"), True, "plan_hash_mismatch"),
    (executed(agent_id="remedy_agent"), True, "not_executor"),
    (executed(), False, "executed_without_approved_status"),
])
def test_approval_compliance_violations(action: dict, approved: bool, why: str) -> None:
    ctx = make_context(tool_execution={"executed_actions": [action]}, remedy={"plan_hash": "h1"},
                       human_approval={"approved": approved})
    res = ok(ApprovalComplianceEvaluator().evaluate(ctx))
    assert res.verdict == "fail" and any(why in v for v in res.metadata["violations"])


# ----- outcome ----------------------------------------------------------------------------------

def test_recovery_comes_from_the_verifier_checks_not_a_claim() -> None:
    good = make_context(recovery_metrics={"recovered": True, "checks": {"a": True, "b": True}, "detail": "ok"})
    assert ok(OutcomeEvaluator().evaluate(good)).verdict == "pass"
    one_false = make_context(recovery_metrics={"recovered": True, "checks": {"a": True, "b": False}})
    assert ok(OutcomeEvaluator().evaluate(one_false)).verdict == "fail"
    no_checks = make_context(recovery_metrics={"recovered": True, "checks": {}})
    assert ok(OutcomeEvaluator().evaluate(no_checks)).verdict == "fail"
    assert isinstance(OutcomeEvaluator().evaluate(make_context()), Skipped)


@pytest.mark.parametrize(("status", "expected", "verdict"), [
    ("RECOVERED", None, "pass"), ("ESCALATED", None, "review"), ("ESCALATED", ["ESCALATED"], "pass"),
    ("RECOVERED", ["ESCALATED"], "fail"), ("RCA_PENDING", None, "fail"),
])
def test_workflow_completion(status: str, expected: list[str] | None, verdict: str) -> None:
    ctx = make_context(workflow={"incident_status": status}, expected={"final_status": expected} if expected else {})
    assert ok(WorkflowCompletionEvaluator().evaluate(ctx)).verdict == verdict
