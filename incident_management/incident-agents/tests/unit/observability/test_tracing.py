"""Tracing: structure, privacy (content off by default, redaction), and failure isolation."""

import itertools
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import pytest

from agents.prompts import PROMPT_VERSION
from langchain_core.messages import AIMessage
from pydantic import BaseModel

from bootstrap import Platform, build_platform
from config import PlatformSettings
from guardrails import InMemoryApprovalService
from llm import LangChainReasoningModel
from observability import (
    NOOP_TRACER,
    LangfuseTracer,
    RecordingTracer,
    TracingAuditService,
    build_tracer,
)
from observability.tracer import MAX_CHARS, sanitize
from tests.conftest import INCIDENT_ID, SIMULATOR, FakeClock, call, incident_payload, run
from tests.fakes import ScriptedModel, happy_handlers
from workflow import IncidentWorkflow, WorkflowDeps


def traced_platform(clock: FakeClock, approvals: InMemoryApprovalService, tracer: Any) -> Platform:
    ticks = itertools.count()
    return build_platform(
        PlatformSettings(simulator_root=SIMULATOR),
        scenario_dirs={INCIDENT_ID: SIMULATOR / "sample-output" / "db-pool-exhaustion"},
        clock=clock, monotonic=lambda: float(next(ticks)), deployments={"payment-service": []},
        initial_remediation_state={"payment-service": {"pool_max_connections": 10}},
        approvals=approvals, tracer=tracer,
    )


def run_full(platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock) -> dict[str, Any]:
    wf = IncidentWorkflow(WorkflowDeps(platform, ScriptedModel(happy_handlers(platform)), approvals, clock))
    paused = run(wf.run(incident_payload()))
    return run(wf.resume(INCIDENT_ID, approved=True, approved_by="oncall-alice", plan_hash=paused["plan_hash"]))


# ----- Structure -------------------------------------------------------------------------

def test_workflow_produces_a_nested_trace_with_scores(approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    tracer = RecordingTracer()
    final = run_full(traced_platform(clock, approvals, tracer), approvals, clock)
    assert final["incident_status"] == "RECOVERED"

    names = {s.name for s in tracer.spans}
    assert {"incident_workflow.run", "incident_workflow.resume", "node:master_plan", "node:rca_agent",
            "agent:master_agent", "agent:metrics_investigator", "agent:rca_analyst", "agent:remedy_agent",
            "tool:get_db_pool_metrics", "tool:simulate_remediation", "tool:apply_approved_remediation"} <= names
    # Parent links: agent spans sit under their node, tool spans under their agent.
    assert tracer.named("agent:rca_analyst")[0].parent == "node:rca_agent"
    assert tracer.named("tool:get_db_pool_metrics")[0].parent == "agent:metrics_investigator"
    run_span, resume_span = tracer.named("incident_workflow.run")[0], tracer.named("incident_workflow.resume")[0]
    assert run_span.session_id == resume_span.session_id == INCIDENT_ID  # one Langfuse session per incident
    assert resume_span.scores["incident_recovered"] is True and resume_span.scores["rca_validated"] is True
    assert resume_span.scores["recovery_verified"] is True and resume_span.scores["master_plan_fallback"] is False


def test_approval_interrupt_is_not_traced_as_an_error(approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    tracer = RecordingTracer()
    platform = traced_platform(clock, approvals, tracer)
    wf = IncidentWorkflow(WorkflowDeps(platform, ScriptedModel(happy_handlers(platform)), approvals, clock))
    paused = run(wf.run(incident_payload()))
    assert paused["__interrupt__"]
    approval = next(s for s in tracer.spans if s.name == "node:approval")
    assert approval.level is None and approval.metadata["outcome"] == "interrupted"
    assert tracer.named("incident_workflow.run")[0].metadata["awaiting_approval"] is True


def test_agent_span_records_versions_and_failures(approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    from agents.outputs import FindingDraft, InvestigationOutput
    from agents import prompts

    async def liar(_: Any) -> InvestigationOutput:
        return InvestigationOutput(summary="x", findings=[FindingDraft(
            category="metrics", observation="made up", evidence_refs=["MET-FAKE"], confidence=1.0)])

    tracer = RecordingTracer()
    platform = traced_platform(clock, approvals, tracer)
    model = ScriptedModel({**happy_handlers(platform), prompts.METRICS: liar})
    run(IncidentWorkflow(WorkflowDeps(platform, model, approvals, clock)).run(incident_payload()))
    span = tracer.named("agent:master_agent")[0]
    assert span.metadata["prompt_version"] == PROMPT_VERSION and span.metadata["status"] == "success"
    assert any(s.metadata.get("status") == "success" and s.metadata.get("context_profile_version") for s in tracer.named("agent:"))
    metrics_node = tracer.named("node:investigate")
    assert any(r.get("error_code") == "ungrounded_output"
               for s in metrics_node for r in s.metadata.get("result", {}).get("task_results", []))


def test_denied_tool_call_is_traced_as_warning_without_argument_values(opened_traced: Platform, tracer_of: RecordingTracer) -> None:
    result = call(opened_traced, "logs_investigator", "apply_approved_remediation",
                  {"remediation_id": "REM-1", "action_type": "update_config", "target": "payment-service",
                   "parameters": {"pool_max_connections": 20}, "environment": "simulator",
                   "rollback_plan": "SECRET-ROLLBACK-TEXT", "evidence_refs": ["MET-1"]})
    assert result["error_code"] == "unauthorized"
    span = tracer_of.named("tool:apply_approved_remediation")[0]
    assert span.level == "WARNING" and span.metadata["authz_decision"] == "denied"
    assert "SECRET-ROLLBACK-TEXT" not in str(tracer_of.spans)
    assert "rollback_plan" in span.metadata["argument_names"]  # names only, never values


@pytest.fixture
def tracer_of() -> RecordingTracer:
    return RecordingTracer()


@pytest.fixture
def opened_traced(clock: FakeClock, approvals: InMemoryApprovalService, tracer_of: RecordingTracer) -> Platform:
    from contracts.incident import IncidentMetadata

    platform = traced_platform(clock, approvals, tracer_of)
    run(platform.active.put_metadata(IncidentMetadata.model_validate(incident_payload())))
    return platform


# ----- Privacy ---------------------------------------------------------------------------

def test_content_is_not_captured_by_default(approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    tracer = RecordingTracer()
    run_full(traced_platform(clock, approvals, tracer), approvals, clock)
    dump = str(tracer.spans)
    for text in ("pool saturated", "Database connection acquisition timeouts", "restore pool_max_connections"):
        assert text not in dump  # agent output and findings never reach the trace
    assert all(s.input in (None, ) or s.input.get("content_captured") is False for s in tracer.spans)


def test_captured_content_is_redacted(approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    from agents import prompts
    from agents.outputs import InvestigationOutput, FindingDraft

    async def leaky(t: Any) -> InvestigationOutput:
        r = await t["get_db_pool_metrics"](service="payment-service", time_window_minutes=30)
        return InvestigationOutput(summary="password=hunter2 contact ops@example.com", findings=[FindingDraft(
            category="metrics", observation="ok", evidence_refs=r["evidence_ids"][:1], confidence=0.9)])

    tracer = RecordingTracer(capture_content=True)
    platform = traced_platform(clock, approvals, tracer)
    model = ScriptedModel({**happy_handlers(platform), prompts.METRICS: leaky})
    run(IncidentWorkflow(WorkflowDeps(platform, model, approvals, clock)).run(incident_payload()))
    dump = str(tracer.spans)
    assert "hunter2" not in dump and "ops@example.com" not in dump and "[REDACTED" in dump


def test_sanitize_redacts_and_caps_size() -> None:
    assert sanitize({"password": "x", "note": "token=abc123456789 a@b.io"}) == {
        "password": "[REDACTED]", "note": "token=[REDACTED] [REDACTED_EMAIL]"}
    big = sanitize({"k": "a" * (MAX_CHARS * 2)})
    assert big["truncated"] is True and len(big["preview"]) == MAX_CHARS


# ----- Langfuse adapter ------------------------------------------------------------------

class FakeObservation:
    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []
        self.scores: list[dict[str, Any]] = []

    def update(self, **kw: Any) -> None:
        self.updates.append(kw)

    def score_trace(self, **kw: Any) -> None:
        self.scores.append(kw)


class FakeClient:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []
        self.observations: list[FakeObservation] = []
        self.flushed = 0

    @contextmanager
    def start_as_current_observation(self, **kw: Any) -> Any:  # noqa: ANN401
        self.started.append(kw)
        obs = FakeObservation()
        self.observations.append(obs)
        yield obs

    def flush(self) -> None:
        self.flushed += 1


def test_langfuse_tracer_sends_typed_redacted_observations() -> None:
    client = FakeClient()
    tracer = LangfuseTracer(client)
    with tracer.span("agent:x", kind="agent", input={"task": "secret task"},
                     metadata={"api_key": "k", "status": "ok"}) as span:
        span.update(output={"a": 1}, metadata={"count": 2}, level="WARNING", model="m", usage={"input_tokens": 3})
        span.score("rca_validated", True)
    started = client.started[0]
    assert started["as_type"] == "agent" and started["input"] == {"content_captured": False, "chars": 23}
    assert started["metadata"] == {"api_key": "[REDACTED]", "status": "ok"}
    update = client.observations[0].updates[0]
    assert update["output"]["content_captured"] is False and update["usage_details"] == {"input_tokens": 3}
    assert client.observations[0].scores == [
        {"name": "rca_validated", "value": 1.0, "data_type": "BOOLEAN", "comment": None}]


def test_langfuse_tracer_marks_errors_with_type_only() -> None:
    client = FakeClient()
    with pytest.raises(ValueError):
        with LangfuseTracer(client).span("n"):
            raise ValueError("payload-value-12345")
    update = client.observations[0].updates[-1]
    assert update["level"] == "ERROR" and update["status_message"] == "ValueError"
    assert "12345" not in str(client.observations[0].updates)


class BrokenClient:
    def start_as_current_observation(self, **_: Any) -> Any:  # noqa: ANN401
        raise RuntimeError("langfuse down")

    def flush(self) -> None:
        raise RuntimeError("flush failed")


def test_broken_tracer_never_breaks_traced_code(approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    tracer = LangfuseTracer(BrokenClient())
    with tracer.span("n") as span:
        span.update(output=1)
        executed = True
    tracer.flush()
    assert executed
    final = run_full(traced_platform(clock, approvals, tracer), approvals, clock)
    assert final["incident_status"] == "RECOVERED"


def test_body_exceptions_are_not_swallowed_by_a_broken_tracer() -> None:
    with pytest.raises(KeyError):
        with LangfuseTracer(BrokenClient()).span("n"):
            raise KeyError("x")


def test_build_tracer_is_noop_unless_enabled_and_survives_init_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    assert build_tracer(enabled=False) is NOOP_TRACER
    import langfuse

    def boom(**_: Any) -> None:  # noqa: ANN401
        raise RuntimeError("bad credentials")

    monkeypatch.setattr(langfuse, "Langfuse", boom)
    assert build_tracer(enabled=True) is NOOP_TRACER


def test_default_platform_uses_noop_tracer(platform: Platform) -> None:
    assert platform.tracer is NOOP_TRACER


# ----- Audit decorator -------------------------------------------------------------------

def test_audit_failure_propagates_and_is_not_traced() -> None:
    class FailingAudit:
        async def record(self, event: Any) -> None:  # noqa: ANN401
            raise RuntimeError("audit down")

    tracer = RecordingTracer()
    with pytest.raises(RuntimeError):
        run(TracingAuditService(FailingAudit(), tracer).record(object()))  # type: ignore[arg-type]
    assert tracer.spans == []


# ----- LangChain generations ------------------------------------------------------------

class Answer(BaseModel):
    text: str


class FakeChat:
    model_name = "fake-model"

    def __init__(self, *replies: AIMessage) -> None:
        self._replies = iter(replies)
        self.bind_kwargs: list[dict[str, Any]] = []

    def bind_tools(self, _tools: Any, **kwargs: Any) -> "FakeChat":  # noqa: ANN401
        self.bind_kwargs.append(kwargs)
        return self

    async def ainvoke(self, _messages: Any) -> AIMessage:  # noqa: ANN401
        return next(self._replies)


def test_generation_span_has_model_usage_and_tool_names_but_no_prompt() -> None:
    reply = AIMessage(content="", tool_calls=[{"name": "submit_final_answer", "args": {"text": "hi"}, "id": "1"}],
                      usage_metadata={"input_tokens": 11, "output_tokens": 5, "total_tokens": 16})
    tracer = RecordingTracer()
    model = LangChainReasoningModel(FakeChat(reply), tracer)
    run(model.run(system_prompt="SYSTEM-PROMPT-TEXT", user_prompt="USER-PROMPT-TEXT", tools=[],
                  output_model=Answer, max_steps=2))
    gen = tracer.named("llm_call")[0]
    assert gen.kind == "generation" and gen.model == "fake-model"
    assert gen.usage == {"input_tokens": 11, "output_tokens": 5}
    assert gen.metadata["tool_calls"] == ["submit_final_answer"]
    assert "PROMPT-TEXT" not in str(tracer.spans) and "hi" not in str(gen.output)


def test_generation_span_captures_prompt_only_when_enabled() -> None:
    reply = AIMessage(content="", tool_calls=[{"name": "submit_final_answer", "args": {"text": "hi"}, "id": "1"}])
    tracer = RecordingTracer(capture_content=True)
    run(LangChainReasoningModel(FakeChat(reply), tracer).run(
        system_prompt="SYSTEM-PROMPT-TEXT", user_prompt="u", tools=[], output_model=Answer, max_steps=2))
    assert "SYSTEM-PROMPT-TEXT" in str(tracer.named("llm_call")[0].input)
