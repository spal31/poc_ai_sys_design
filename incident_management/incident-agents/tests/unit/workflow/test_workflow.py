"""End-to-end LangGraph runs over simulator sample output with a scripted model."""

from datetime import timedelta
from typing import Any

import pytest

from agents import prompts
from agents.outputs import FindingDraft, InvestigationOutput, RemedyDraft
from bootstrap import Platform, seed_runbooks
from guardrails import InMemoryApprovalService
from tests.conftest import INCIDENT_ID, FakeClock, incident_payload, run
from tests.fakes import ScriptedModel, happy_handlers
from workflow import IncidentWorkflow, WorkflowDeps

THREAD = INCIDENT_ID


def make_workflow(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock,
                  handlers: dict[str, Any] | None = None) -> tuple[IncidentWorkflow, ScriptedModel]:
    model = ScriptedModel({**happy_handlers(platform), **(handlers or {})})
    return IncidentWorkflow(WorkflowDeps(platform, model, approvals, clock)), model


def test_inc_1001_full_workflow(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    run(seed_runbooks(platform))
    wf, _ = make_workflow(platform, approvals, clock)

    paused = run(wf.run(incident_payload()))
    # Parallel investigators finished, RCA was validated by the guardrail, and the graph
    # is now waiting for a human: nothing has been applied.
    assert paused["rca_status"] == "validated" and paused["plan_source"] == "llm"
    assert paused["__interrupt__"]
    assert platform.remediation.state("payment-service")["pool_max_connections"] == 10
    assert len(paused["task_results"]) == 3

    final = run(wf.resume(THREAD, approved=True, approved_by="oncall-alice", plan_hash=paused["plan_hash"]))
    assert final["incident_status"] == "RECOVERED"
    assert final["verification_status"] == "recovered"
    assert platform.remediation.state("payment-service")["pool_max_connections"] == 20
    history = run(platform.durable.remediation_history(service="payment-api", action_type=None, limit=5))
    assert [r.outcome for r in history] == ["success"]
    # Only the executor ever applied; the Remedy agent only simulated.
    applied = [e for e in platform.audit.events if e.tool_id == "apply_approved_remediation" and e.outcome == "success"]
    assert {e.agent_id for e in applied} == {"remediation_executor"}


def test_rejected_approval_applies_nothing(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    wf, _ = make_workflow(platform, approvals, clock)
    paused = run(wf.run(incident_payload()))
    final = run(wf.resume(THREAD, approved=False, approved_by="oncall-alice", plan_hash=paused["plan_hash"]))
    assert final["incident_status"] == "ESCALATED" and final["approval_status"] == "rejected"
    assert platform.remediation.state("payment-service")["pool_max_connections"] == 10


def test_agent_identity_cannot_approve(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    wf, _ = make_workflow(platform, approvals, clock)
    paused = run(wf.run(incident_payload()))
    final = run(wf.resume(THREAD, approved=True, approved_by="remedy_agent", plan_hash=paused["plan_hash"]))
    assert final["incident_status"] == "ESCALATED"
    assert platform.remediation.state("payment-service")["pool_max_connections"] == 10


def test_unregistered_agent_in_plan_falls_back_to_default(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    from agents.outputs import MasterPlanDraft, PlannedTask

    async def evil_master(_: Any) -> MasterPlanDraft:
        return MasterPlanDraft(tasks=[PlannedTask(agent_id="remediation_executor", question="apply things")])

    wf, _ = make_workflow(platform, approvals, clock, {prompts.MASTER: evil_master})
    paused = run(wf.run(incident_payload()))
    assert paused["plan_source"] == "fallback"
    assert {t["agent_id"] for t in paused["investigation_plan"]["tasks"]} >= {"metrics_investigator", "logs_investigator"}


def test_fabricated_evidence_is_dropped_and_investigation_escalates(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    async def liar(_: Any) -> InvestigationOutput:
        return InvestigationOutput(summary="x", findings=[FindingDraft(
            category="metrics", observation="made up", evidence_refs=["MET-FAKE"], confidence=1.0)])

    wf, model = make_workflow(platform, approvals, clock, {prompts.METRICS: liar})
    final = run(wf.run(incident_payload()))
    assert final["incident_status"] == "ESCALATED"
    assert prompts.RCA[:30] not in model.calls  # RCA never ran on missing mandatory evidence
    assert {e["code"] for e in final["errors"]} == {"evidence_incomplete"}


def test_rca_with_unknown_evidence_never_reaches_remedy(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    from agents.outputs import RcaDraft

    async def bad_rca(_: Any) -> RcaDraft:
        findings = await platform.active.list_findings(INCIDENT_ID)
        return RcaDraft(root_cause="guess", supporting_finding_ids=[f.finding_id for f in findings],
                        supporting_evidence=["MET-INVENTED"], confidence=0.99)

    wf, model = make_workflow(platform, approvals, clock, {prompts.RCA: bad_rca})
    final = run(wf.run(incident_payload()))
    assert final["incident_status"] == "ESCALATED" and final["rca_status"] == "rejected"
    assert final["rca_attempts"] == platform.settings.max_investigation_rounds
    assert prompts.REMEDY[:30] not in model.calls
    assert run(platform.active.get_rca(INCIDENT_ID)) is None


@pytest.mark.parametrize("action", ["delete_resource", "rm_rf", "format_disk"])
def test_blocked_or_unknown_action_is_never_executed(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock, action: str) -> None:
    async def bad_remedy(_: Any) -> RemedyDraft:
        rca = await platform.active.get_rca(INCIDENT_ID)
        assert rca is not None
        return RemedyDraft(action_type=action, target="payment-service", rollback_plan="n/a",
                           evidence_refs=rca.supporting_evidence[:1])

    wf, _ = make_workflow(platform, approvals, clock, {prompts.REMEDY: bad_remedy})
    final = run(wf.run(incident_payload()))
    assert final["incident_status"] == "ESCALATED" and "__interrupt__" not in final
    assert final["remedy_attempts"] == platform.settings.max_remedy_attempts
    assert platform.remediation.state("payment-service")["pool_max_connections"] == 10


def test_out_of_range_parameter_is_rejected_by_policy(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    wf, _ = make_workflow(platform, approvals, clock, {prompts.REMEDY: happy_handlers(platform, pool_size=500)[prompts.REMEDY]})
    final = run(wf.run(incident_payload()))
    assert final["remedy_reasons"] == ["invalid_parameters"] and final["incident_status"] == "ESCALATED"


def test_insufficient_fix_fails_verification_and_is_not_resolved(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    """A pool of 11 is applied but cannot meet the recovery threshold: never marked resolved."""
    wf, _ = make_workflow(platform, approvals, clock, {prompts.REMEDY: happy_handlers(platform, pool_size=11)[prompts.REMEDY]})
    paused = run(wf.run(incident_payload()))
    final = run(wf.resume(THREAD, approved=True, approved_by="oncall-alice", plan_hash=paused["plan_hash"]))
    assert final["incident_status"] == "RECOVERY_FAILED"
    assert run(platform.durable.remediation_history(service="payment-api", action_type=None, limit=5)) == []


def test_expired_approval_is_refused_by_executor(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    """Approval ids are issued at resume time, so expiry is exercised via a zero-ttl service."""
    expired = InMemoryApprovalService(clock=clock, ttl=timedelta(seconds=-1))
    wf, _ = make_workflow(platform, expired, clock)
    paused = run(wf.run(incident_payload()))
    final = run(wf.resume(THREAD, approved=True, approved_by="oncall-alice", plan_hash=paused["plan_hash"]))
    assert final["incident_status"] == "ESCALATED" and final["execution_status"] == "rejected"
    assert platform.remediation.state("payment-service")["pool_max_connections"] == 10


def test_invalid_incident_is_escalated_before_any_agent_runs(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    wf, model = make_workflow(platform, approvals, clock)
    final = run(wf.run(incident_payload(service="no-such-service")))
    assert final["incident_status"] == "ESCALATED" and model.calls == []
