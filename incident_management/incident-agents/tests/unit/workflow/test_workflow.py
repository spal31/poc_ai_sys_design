"""End-to-end LangGraph runs over simulator sample output with a scripted model."""

from datetime import timedelta
from typing import Any

import pytest

from agents import prompts
from agents.outputs import FindingDraft, InvestigationOutput, RcaDraft, RemedyDraft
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


def test_investigators_are_not_offered_the_memory_write_tools(
    platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock
) -> None:
    offered: dict[str, set[str]] = {}

    def spy(agent: str, inner: Any) -> Any:
        async def handler(t: dict[str, Any]) -> InvestigationOutput:
            offered[agent] = set(t)
            return await inner(t)
        return handler

    handlers = happy_handlers(platform)
    for agent, prompt in [("metrics", prompts.METRICS), ("logs", prompts.LOGS), ("infra", prompts.INFRASTRUCTURE)]:
        handlers[prompt] = spy(agent, handlers[prompt])
    wf, _ = make_workflow(platform, approvals, clock, handlers)
    run(wf.run(incident_payload()))
    assert set(offered) == {"metrics", "logs", "infra"}
    for tools in offered.values():
        assert not tools & {"save_agent_finding", "save_agent_summary"}
        assert "get_recent_findings" in tools  # read access to memory is kept


def test_conflicting_finding_id_is_a_failed_task_not_a_store_outage(
    platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock
) -> None:
    text = "DB pool utilization reached 100%"

    async def metrics(t: dict[str, Any]) -> InvestigationOutput:
        r = await t["get_db_pool_metrics"](service="payment-service", time_window_minutes=30)
        refs = r["evidence_ids"][:3]
        # Same id (same text) already stored with different content: the runner's save conflicts.
        await platform.memory_service.save_finding(
            agent_id="metrics_investigator", incident_id=INCIDENT_ID, service="payment-service",
            category="metrics", observation=text, evidence_refs=refs, confidence=0.4, contradicts=[])
        return InvestigationOutput(summary="pool saturated", findings=[FindingDraft(
            category="metrics", observation=text, evidence_refs=refs, confidence=0.9)])

    wf, _ = make_workflow(platform, approvals, clock, {prompts.METRICS: metrics})
    final = run(wf.run(incident_payload()))
    codes = {r["error_code"] for r in final["task_results"] if r["agent_id"] == "metrics_investigator"}
    assert codes == {"ungrounded_output"}  # not context_unavailable / store_unavailable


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


def test_remedy_keeps_grounded_citations_and_drops_wrong_ones(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    """The model cited the RCA id and a retyped id next to a real one: the real one carries the proposal."""
    async def remedy(_: Any) -> RemedyDraft:
        rca = await platform.active.get_rca(INCIDENT_ID)
        assert rca is not None
        good = rca.supporting_evidence[0]
        return RemedyDraft(action_type="update_config", target="payment-service",
                           parameters={"pool_max_connections": 20}, rollback_plan="restore pool_max_connections=10",
                           evidence_refs=[f"RCA-{INCIDENT_ID}", good[:-1] + "0", good])

    wf, _ = make_workflow(platform, approvals, clock, {prompts.REMEDY: remedy})
    paused = run(wf.run(incident_payload()))
    assert "__interrupt__" in paused and paused["remedy_status"] == "ready"
    refs = paused["remediation"]["evidence_refs"]
    assert len(refs) == 1 and not refs[0].startswith("RCA-")


def test_remedy_with_only_ungrounded_citations_is_rejected(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    async def remedy(_: Any) -> RemedyDraft:
        return RemedyDraft(action_type="update_config", target="payment-service",
                           parameters={"pool_max_connections": 20}, rollback_plan="n/a",
                           evidence_refs=[f"RCA-{INCIDENT_ID}", "LOG-" + "0" * 32])

    wf, _ = make_workflow(platform, approvals, clock, {prompts.REMEDY: remedy})
    final = run(wf.run(incident_payload()))
    assert final["remedy_reasons"] == ["ungrounded_evidence"] and final["incident_status"] == "ESCALATED"


def test_remedy_retry_feedback_says_how_to_fix_known_reasons() -> None:
    from agents.remedy import feedback_for

    assert feedback_for([]) == ""
    text = feedback_for(["ungrounded_evidence", "invalid_parameters"])
    assert "pool_max_connections" in text and "supporting evidence ids" in text
    assert feedback_for(["simulation_error"]) == "Previous proposal failed: simulation_error"


def test_rca_and_remedy_final_output_is_logged_redacted(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock, caplog: pytest.LogCaptureFixture) -> None:
    async def rca(_: Any) -> RcaDraft:
        findings = await platform.active.list_findings(INCIDENT_ID)
        return RcaDraft(root_cause="Pool exhausted; api_key=sk-ABCDEF1234567890XYZ leaked in log",
                        supporting_finding_ids=[f.finding_id for f in findings],
                        supporting_evidence=sorted({e for f in findings for e in f.evidence_refs}), confidence=0.85)

    with caplog.at_level("INFO"):
        wf, _ = make_workflow(platform, approvals, clock, {prompts.RCA: rca})
        run(wf.run(incident_payload()))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "rca_result" in text and "status=validated" in text and "Pool exhausted" in text
    assert "sk-ABCDEF1234567890XYZ" not in text
    assert "remedy_result" in text and "action=update_config" in text and "pool_max_connections" in text
