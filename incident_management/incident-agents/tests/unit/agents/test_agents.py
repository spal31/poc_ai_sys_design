"""Runner contract, LangChain tool loop, plan validation, executor and verifier."""

import asyncio
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from pydantic import BaseModel

from agents import prompts
from agents.master import PlanRejectedError, default_plan, validate_plan
from agents.outputs import MasterPlanDraft, PlannedTask
from agents.result import FailureCode
from agents.runner import AgentRunner, AgentSpec
from bootstrap import Platform
from contracts import agents
from contracts.actions import RemediationProposal
from executor import RemediationExecutor
from guardrails import InMemoryApprovalService
from llm import LangChainReasoningModel, ModelOutputError, ModelRun, ModelTransientError
from tests.conftest import INCIDENT_ID, FakeClock, call, run
from verification import RecoveryVerifier

PLAN: dict[str, Any] = {
    "remediation_id": "REM-1001", "incident_id": INCIDENT_ID, "action_type": "update_config",
    "target": "payment-service", "parameters": {"pool_max_connections": 20}, "environment": "simulator",
    "rollback_plan": "restore pool_max_connections=10",
}


class Answer(BaseModel):
    text: str


class FakeChat:
    def __init__(self, *replies: AIMessage) -> None:
        self._replies = iter(replies)
        self.bind_kwargs: list[dict[str, Any]] = []

    def bind_tools(self, _tools: Any, **kwargs: Any) -> "FakeChat":  # noqa: ANN401
        self.bind_kwargs.append(kwargs)
        return self

    async def ainvoke(self, _messages: Any) -> AIMessage:  # noqa: ANN401
        return next(self._replies)


def tool_call(name: str, args: dict[str, Any], call_id: str = "c1") -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


# ----- LangChain tool loop ---------------------------------------------------------------

def test_tool_loop_goes_through_gateway_and_tracks_evidence(opened: Platform) -> None:
    from agents.runner import trusted_context

    ctx = trusted_context(agents.METRICS, INCIDENT_ID, "simulator", "corr")
    tools = opened.discovery.discover(ctx, ("metrics",))
    model = LangChainReasoningModel(FakeChat(
        tool_call("get_db_pool_metrics", {"service": "payment-service", "time_window_minutes": 30}),
        tool_call("submit_final_answer", {"text": "done"}, "c2")))
    result = run(model.run(system_prompt="s", user_prompt="u", tools=tools, output_model=Answer, max_steps=4))
    assert result.output.text == "done" and result.tool_calls == 1 and result.evidence_ids
    assert any(e.tool_id == "get_db_pool_metrics" and e.agent_id == agents.METRICS for e in opened.audit.events)


def test_tool_loop_never_executes_an_undiscovered_tool(opened: Platform) -> None:
    from agents.runner import trusted_context

    ctx = trusted_context(agents.METRICS, INCIDENT_ID, "simulator", "corr")
    tools = opened.discovery.discover(ctx, ("metrics",))
    model = LangChainReasoningModel(FakeChat(
        tool_call("apply_approved_remediation", PLAN), tool_call("submit_final_answer", {"text": "x"}, "c2")))
    run(model.run(system_prompt="s", user_prompt="u", tools=tools, output_model=Answer, max_steps=4))
    assert not any(e.tool_id == "apply_approved_remediation" for e in opened.audit.events)
    assert opened.remediation.state("payment-service")["pool_max_connections"] == 10


@pytest.mark.parametrize("replies,code", [
    ([AIMessage(content="plain text")] * 3, "no_structured_answer"),
    ([tool_call("submit_final_answer", {"wrong": 1}, str(i)) for i in range(3)], "invalid_structured_output"),
    ([tool_call("nope", {}, str(i)) for i in range(3)], "step_limit_exceeded"),
])
def test_tool_loop_failures_are_typed(replies: list[AIMessage], code: str) -> None:
    model = LangChainReasoningModel(FakeChat(*replies))
    with pytest.raises(ModelOutputError) as err:
        run(model.run(system_prompt="s", user_prompt="u", tools=[], output_model=Answer, max_steps=3))
    assert err.value.code == code


def test_rejected_answer_is_repaired_with_value_free_feedback() -> None:
    secret = "sk-ABCDEF1234567890"
    chat = RecordingChat(
        tool_call("submit_final_answer", {"text": 5, "extra": secret}, "a"),
        tool_call("submit_final_answer", {"text": "fixed"}, "b"))
    result = run(LangChainReasoningModel(chat).run(
        system_prompt="s", user_prompt="u", tools=[], output_model=Answer, max_steps=4))
    assert result.output.text == "fixed"
    feedback = chat.seen[1][-1]
    assert feedback.type == "tool" and feedback.tool_call_id == "a" and "text" in feedback.content
    assert secret not in feedback.content
    assert chat.bind_kwargs[-1] == {"tool_choice": "submit_final_answer"}  # repair step is forced


def test_findings_with_too_many_citations_are_capped_not_rejected() -> None:
    from agents.outputs import FindingDraft, MAX_CITATIONS

    refs = [f"LOG-{i:04d}" for i in range(38)] + ["LOG-0000"]
    draft = FindingDraft(category="logs", observation="pool exhausted", evidence_refs=refs, confidence=0.9)
    assert draft.evidence_refs == refs[:MAX_CITATIONS]
    with pytest.raises(ValueError):
        FindingDraft(category="logs", observation="x", evidence_refs=[], confidence=0.5)


def test_model_garbled_incident_id_cannot_widen_or_break_scope(opened: Platform) -> None:
    from agents.runner import trusted_context

    ctx = trusted_context(agents.METRICS, INCIDENT_ID, "simulator", "corr")
    (tool,) = opened.discovery.discover(ctx, ("metrics",), exclude={"query_prometheus"})
    args = {"service": "payment-service", "time_window_minutes": 30}
    for bad in (INCIDENT_ID[:-3], "INC-2002"):
        assert run(tool.ainvoke({**args, "incident_id": bad}))["status"] == "ok"


def test_log_search_truncates_instead_of_exceeding_the_output_cap(opened: Platform) -> None:
    result = call(opened, agents.LOGS, "search_application_logs",
                  {"service": "payment-service", "time_window_minutes": 60, "limit": 50})
    assert result["status"] == "ok", result
    data = result["data"]
    assert data["entries"] and len(data["entries"]) < data["total_matches"] and data["truncated"]


class RecordingChat(FakeChat):
    def __init__(self, *replies: AIMessage) -> None:
        super().__init__(*replies)
        self.seen: list[list[Any]] = []

    async def ainvoke(self, messages: Any) -> AIMessage:  # noqa: ANN401
        self.seen.append(list(messages))
        return await super().ainvoke(messages)


def test_plain_text_reply_is_discarded_and_the_model_is_reminded_to_call_the_answer_tool() -> None:
    chat = RecordingChat(AIMessage(content="The root cause is Redis."), tool_call("submit_final_answer", {"text": "done"}))
    model = LangChainReasoningModel(chat)
    result = run(model.run(system_prompt="s", user_prompt="u", tools=[], output_model=Answer, max_steps=4))
    assert result.output.text == "done"  # the prose was not used as the answer
    reminder = chat.seen[1][-1]
    assert reminder.type == "human" and "submit_final_answer" in reminder.content


def test_format_reminders_are_bounded_and_consume_steps() -> None:
    from llm.langchain_model import MAX_FORMAT_NUDGES

    chat = RecordingChat(*[AIMessage(content="prose")] * 10)
    model = LangChainReasoningModel(chat)
    with pytest.raises(ModelOutputError) as err:
        run(model.run(system_prompt="s", user_prompt="u", tools=[], output_model=Answer, max_steps=8))
    assert err.value.code == "no_structured_answer"
    assert len(chat.seen) == MAX_FORMAT_NUDGES + 1


def test_reminders_cannot_exceed_the_step_limit() -> None:
    chat = RecordingChat(*[AIMessage(content="prose")] * 10)
    with pytest.raises(ModelOutputError) as err:
        run(LangChainReasoningModel(chat).run(
            system_prompt="s", user_prompt="u", tools=[], output_model=Answer, max_steps=2))
    assert err.value.code == "step_limit_exceeded" and len(chat.seen) == 2


def test_answer_tool_is_forced_only_on_the_last_step() -> None:
    chat = RecordingChat(tool_call("nope", {}, "a"), tool_call("nope", {}, "b"), tool_call("submit_final_answer", {"text": "ok"}))
    result = run(LangChainReasoningModel(chat).run(
        system_prompt="s", user_prompt="u", tools=[], output_model=Answer, max_steps=3))
    assert result.output.text == "ok"
    # Steps 1-2 use the unforced binding (one bind call), step 3 forces submit_final_answer.
    assert chat.bind_kwargs == [{}, {"tool_choice": "submit_final_answer"}]


def test_answer_tool_is_forced_after_a_prose_reply() -> None:
    chat = RecordingChat(AIMessage(content="prose"), tool_call("submit_final_answer", {"text": "ok"}))
    run(LangChainReasoningModel(chat).run(
        system_prompt="s", user_prompt="u", tools=[], output_model=Answer, max_steps=8))
    assert chat.bind_kwargs == [{}, {"tool_choice": "submit_final_answer"}]


def test_answer_tool_is_not_forced_while_the_model_is_still_working() -> None:
    chat = RecordingChat(tool_call("submit_final_answer", {"text": "ok"}))
    run(LangChainReasoningModel(chat).run(
        system_prompt="s", user_prompt="u", tools=[], output_model=Answer, max_steps=8))
    assert chat.bind_kwargs == [{}]


def test_discovery_exclude_hides_a_tool_but_keeps_the_rest(opened: Platform) -> None:
    from agents.runner import trusted_context

    ctx = trusted_context(agents.METRICS, INCIDENT_ID, "simulator", "corr")
    everything = {t.name for t in opened.discovery.discover(ctx, ("memory",))}
    narrowed = {t.name for t in opened.discovery.discover(ctx, ("memory",), exclude=("save_agent_finding",))}
    assert "save_agent_finding" in everything
    assert narrowed == everything - {"save_agent_finding"}


def test_investigator_specs_exclude_the_runner_owned_write_tools() -> None:
    from agents.investigators import SPECS

    for spec in SPECS.values():
        assert {"save_agent_finding", "save_agent_summary"} <= set(spec.excluded_tools)


def test_master_prompt_tells_the_model_to_plan_without_memory_lookups() -> None:
    assert "submit_final_answer" in prompts.MASTER and "do not call memory tools" in prompts.MASTER


# ----- Runner ----------------------------------------------------------------------------

class FlakyModel:
    def __init__(self, failures: list[Exception]) -> None:
        self.failures, self.attempts = failures, 0

    async def run(self, **_: Any) -> ModelRun[Answer]:
        self.attempts += 1
        if self.failures:
            raise self.failures.pop(0)
        return ModelRun(output=Answer(text="ok"))


def runner_for(platform: Platform, model: Any, clock: FakeClock) -> tuple[AgentRunner, list[float]]:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    return AgentRunner(platform, model, clock=clock, sleep=fake_sleep, jitter=lambda: 0.0), sleeps


SPEC = AgentSpec(agents.MASTER, prompts.MASTER, ("memory",))


def test_runner_retries_transient_errors_with_backoff(opened: Platform, clock: FakeClock) -> None:
    model = FlakyModel([ModelTransientError()])
    runner, sleeps = runner_for(opened, model, clock)
    result = run(runner.run(SPEC, incident_id=INCIDENT_ID, task="plan", output_model=Answer))
    assert result.status == "success" and model.attempts == 2 and len(sleeps) == 1


def test_runner_returns_failure_data_after_bounded_retries(opened: Platform, clock: FakeClock) -> None:
    model = FlakyModel([ModelTransientError(), ModelTransientError(), ModelTransientError()])
    runner, _ = runner_for(opened, model, clock)
    result = run(runner.run(SPEC, incident_id=INCIDENT_ID, task="plan", output_model=Answer))
    assert result.status == "failed" and result.failure is not None
    assert result.failure.code is FailureCode.MODEL_UNAVAILABLE and result.failure.retryable
    assert model.attempts == opened.settings.max_agent_attempts


def test_runner_does_not_retry_invalid_output(opened: Platform, clock: FakeClock) -> None:
    model = FlakyModel([ModelOutputError("invalid_structured_output")])
    runner, _ = runner_for(opened, model, clock)
    result = run(runner.run(SPEC, incident_id=INCIDENT_ID, task="plan", output_model=Answer))
    assert result.failure is not None and result.failure.code is FailureCode.INVALID_OUTPUT
    assert model.attempts == 1


def test_runner_times_out_a_hung_model(opened: Platform, clock: FakeClock) -> None:
    class Hung:
        async def run(self, **_: Any) -> None:
            await asyncio.sleep(60)

    from bootstrap import build_platform  # settings are frozen: build a fast-timeout platform
    from config import PlatformSettings
    from tests.conftest import SIMULATOR

    p = build_platform(
        PlatformSettings(simulator_root=SIMULATOR, agent_run_timeout_seconds=0.05, max_agent_attempts=1),
        scenario_dirs={}, clock=clock, approvals=InMemoryApprovalService(clock=clock, ttl=__import__("datetime").timedelta(minutes=1)))
    run(p.active.put_metadata(run(opened.active.get_metadata(INCIDENT_ID))))  # type: ignore[arg-type]
    runner, _ = runner_for(p, Hung(), clock)
    result = run(runner.run(SPEC, incident_id=INCIDENT_ID, task="plan", output_model=Answer))
    assert result.failure is not None and result.failure.code is FailureCode.TIMEOUT


def test_runner_fails_closed_for_unknown_incident(platform: Platform, clock: FakeClock) -> None:
    runner, _ = runner_for(platform, FlakyModel([]), clock)
    result = run(runner.run(SPEC, incident_id="INC-NOPE", task="plan", output_model=Answer))
    assert result.failure is not None and result.failure.code is FailureCode.CONTEXT_UNAVAILABLE


# ----- Master plan validation ------------------------------------------------------------

def draft(*agent_ids: str) -> MasterPlanDraft:
    return MasterPlanDraft(tasks=[PlannedTask(agent_id=a, question="q") for a in agent_ids])


def test_plan_validator_accepts_required_pair() -> None:
    plan = validate_plan(INCIDENT_ID, draft("metrics_investigator", "logs_investigator"))
    assert plan.plan_id == "PLAN-INC-1001" and len(plan.tasks) == 2


@pytest.mark.parametrize("ids,reason", [
    (["metrics_investigator", "remediation_executor"], "unregistered_agent"),
    (["metrics_investigator", "metrics_investigator", "logs_investigator"], "duplicate_agent"),
    (["metrics_investigator"], "missing_required_agent"),
])
def test_plan_validator_rejects(ids: list[str], reason: str) -> None:
    with pytest.raises(PlanRejectedError) as err:
        validate_plan(INCIDENT_ID, draft(*ids))
    assert reason in err.value.reasons


def test_default_plan_covers_required_agents() -> None:
    assert {t.agent_id for t in default_plan(INCIDENT_ID).tasks} >= {"metrics_investigator", "logs_investigator"}


# ----- Executor and verifier -------------------------------------------------------------

def sandboxed(platform: Platform, **overrides: Any) -> RemediationProposal:
    from tests.conftest import ready_for_remediation

    evidence = ready_for_remediation(platform)
    proposal = RemediationProposal.model_validate({**PLAN, **overrides, "evidence_refs": [evidence]})
    assert call(platform, agents.REMEDY, "simulate_remediation", proposal.model_dump(mode="json"))["status"] == "ok"
    return proposal


def test_executor_rejects_missing_approval(opened: Platform) -> None:
    proposal = sandboxed(opened)
    outcome = run(RemediationExecutor(opened).execute(proposal, approval_id=None, environment="simulator", correlation_id="c"))
    assert outcome.status == "rejected"
    assert opened.remediation.state("payment-service")["pool_max_connections"] == 10


def test_executor_rejects_plan_changed_after_approval(opened: Platform, approvals: InMemoryApprovalService) -> None:
    proposal = sandboxed(opened)
    approval = approvals.approve(proposal, approved_by="oncall-alice")
    changed = proposal.model_copy(update={"parameters": {"pool_max_connections": 40}})
    outcome = run(RemediationExecutor(opened).execute(changed, approval_id=approval.approval_id, environment="simulator", correlation_id="c"))
    assert outcome.status == "rejected"
    assert opened.remediation.state("payment-service")["pool_max_connections"] == 10


def test_executor_approval_is_single_use(opened: Platform, approvals: InMemoryApprovalService) -> None:
    proposal = sandboxed(opened)
    approval = approvals.approve(proposal, approved_by="oncall-alice")
    executor = RemediationExecutor(opened)
    first = run(executor.execute(proposal, approval_id=approval.approval_id, environment="simulator", correlation_id="c"))
    second = run(executor.execute(proposal, approval_id=approval.approval_id, environment="simulator", correlation_id="c"))
    assert first.status == "completed" and second.status == "rejected"


def test_verifier_checks_state_and_threshold(opened: Platform, approvals: InMemoryApprovalService) -> None:
    proposal = sandboxed(opened)
    verifier = RecoveryVerifier(opened)
    assert not run(verifier.verify(proposal)).recovered  # nothing applied yet
    approval = approvals.approve(proposal, approved_by="oncall-alice")
    run(RemediationExecutor(opened).execute(proposal, approval_id=approval.approval_id, environment="simulator", correlation_id="c"))
    result = run(verifier.verify(proposal))
    assert result.recovered and result.projected_pool_utilization_percent == 50.0


def test_verifier_fails_closed_for_actions_without_a_model(opened: Platform) -> None:
    proposal = RemediationProposal.model_validate({
        **PLAN, "action_type": "restart_pod", "parameters": {}, "evidence_refs": ["MET-1"]})
    assert not run(RecoveryVerifier(opened).verify(proposal)).recovered
