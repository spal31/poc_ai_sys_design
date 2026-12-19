"""The evaluation sink observes stage completions and can never change what the workflow does."""

from collections.abc import Mapping
from typing import Any

from bootstrap import Platform
from guardrails import InMemoryApprovalService
from tests.conftest import FakeClock, incident_payload, run
from tests.fakes import ScriptedModel, happy_handlers
from workflow import IncidentWorkflow, WorkflowDeps


class RecordingSink:
    def __init__(self) -> None:
        self.stages: list[str] = []
        self.states: list[Mapping[str, Any]] = []

    async def stage_completed(self, stage: str, state: Mapping[str, Any], *, langfuse_trace_id: str | None) -> None:
        self.stages.append(stage)
        self.states.append(state)


class BrokenSink:
    async def stage_completed(self, stage: str, state: Mapping[str, Any], *, langfuse_trace_id: str | None) -> None:
        raise RuntimeError("sink down")


def _workflow(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock, sink: Any) -> IncidentWorkflow:
    model = ScriptedModel(happy_handlers(platform))
    return IncidentWorkflow(WorkflowDeps(platform, model, approvals, clock, evaluation_sink=sink))


def test_stages_are_emitted_in_order_and_incident_completed_waits_for_the_approval(
    platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock
) -> None:
    sink = RecordingSink()
    wf = _workflow(platform, approvals, clock, sink)
    paused = run(wf.run(incident_payload()))
    assert sink.stages == ["investigation_completed", "rca_completed", "remedy_plan_generated"]
    run(wf.resume("INC-1001", approved=True, approved_by="oncall-alice", plan_hash=paused["plan_hash"]))
    assert sink.stages[3:] == ["remediation_completed", "verification_completed", "incident_completed"]
    assert all(s.get("trace_id") for s in sink.states)  # execution id travels with every stage


def test_a_failing_sink_does_not_change_the_outcome(
    platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock
) -> None:
    wf = _workflow(platform, approvals, clock, BrokenSink())
    paused = run(wf.run(incident_payload()))
    final = run(wf.resume("INC-1001", approved=True, approved_by="oncall-alice", plan_hash=paused["plan_hash"]))
    assert final["incident_status"] == "RECOVERED"


def test_no_sink_is_the_default(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    deps = WorkflowDeps(platform, ScriptedModel(happy_handlers(platform)), approvals, clock)
    assert deps.evaluation_sink is None
