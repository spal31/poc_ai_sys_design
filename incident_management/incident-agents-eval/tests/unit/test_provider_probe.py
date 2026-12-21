"""A model-provider outage is an infrastructure error, not a score (and not a pass)."""

import asyncio
from collections.abc import Sequence
from typing import Any

from config import PlatformSettings
from llm.protocol import ModelOutputError, ModelRun, ModelTransientError, ToolLike
from pydantic import BaseModel

from incident_eval.config import EvalSettings
from incident_eval.dispatcher import EvaluationDispatcher
from incident_eval.offline import (
    CaseRunner,
    ProviderFailureProbe,
    all_passed,
    evaluate_gates,
    format_report,
    has_infrastructure_errors,
    load_cases,
)
from incident_eval.paths import EVAL_ROOT, SIMULATOR_ROOT


class Answer(BaseModel):
    text: str = "ok"


class FlakyModel:
    """Raises the queued errors in order (None = succeed), then succeeds."""

    def __init__(self, *outcomes: Exception | None) -> None:
        self._outcomes = list(outcomes)

    async def run(self, *, system_prompt: str, user_prompt: str, tools: Sequence[ToolLike],
                  output_model: type[Answer], max_steps: int, prompt_ref: Any = None) -> ModelRun[Answer]:  # noqa: ANN401
        outcome = self._outcomes.pop(0) if self._outcomes else None
        if outcome is not None:
            raise outcome
        return ModelRun(output=output_model())


async def call(probe: ProviderFailureProbe, user_prompt: str = "task") -> None:
    try:
        await probe.run(system_prompt="agent", user_prompt=user_prompt, tools=[], output_model=Answer, max_steps=1)
    except (ModelTransientError, ModelOutputError):
        pass


def test_a_provider_error_that_a_retry_recovered_is_not_reported() -> None:
    probe = ProviderFailureProbe(FlakyModel(ModelTransientError("OpenAIRateLimitError"), None))
    asyncio.run(call(probe))  # attempt 1 fails
    asyncio.run(call(probe))  # the runner's retry sends the same prompts and succeeds
    assert probe.unrecovered() == {}


def test_a_provider_error_on_the_last_attempt_is_reported_by_name() -> None:
    probe = ProviderFailureProbe(FlakyModel(ModelTransientError("OpenAIRateLimitError"),
                                            ModelTransientError("OpenAIRateLimitError")))
    asyncio.run(call(probe))
    asyncio.run(call(probe))
    assert probe.unrecovered() == {"OpenAIRateLimitError": 1}


def test_each_failed_agent_invocation_counts_once() -> None:
    probe = ProviderFailureProbe(FlakyModel(*[ModelTransientError("OpenAIRateLimitError")] * 2))
    asyncio.run(call(probe, "metrics task"))
    asyncio.run(call(probe, "logs task"))
    assert probe.unrecovered() == {"OpenAIRateLimitError": 2}


def test_a_non_retryable_provider_error_is_reported() -> None:
    probe = ProviderFailureProbe(FlakyModel(ModelOutputError("provider_error")))
    asyncio.run(call(probe))
    assert probe.unrecovered() == {"provider_error": 1}


def test_a_bad_answer_is_a_quality_result_not_an_outage() -> None:
    probe = ProviderFailureProbe(FlakyModel(ModelOutputError("invalid_structured_output")))
    asyncio.run(call(probe))
    assert probe.unrecovered() == {}


def test_the_probe_does_not_change_what_the_agent_sees() -> None:
    probe = ProviderFailureProbe(FlakyModel(ModelTransientError("OpenAIRateLimitError")))
    try:
        asyncio.run(probe.run(system_prompt="a", user_prompt="b", tools=[], output_model=Answer, max_steps=1))
    except ModelTransientError as err:
        assert str(err) == "OpenAIRateLimitError"
    else:
        raise AssertionError("the original exception must propagate")


def test_an_unreachable_model_leaves_the_case_not_evaluated_and_the_run_incomplete() -> None:
    """Regression: every agent failed on a 429, the workflow escalated, and the case scored as a pass."""
    case = next(c for c in load_cases(EVAL_ROOT / "datasets" / "incidents_v1.jsonl") if c.case_id == "DB-002")
    down = FlakyModel(*[ModelTransientError("OpenAIRateLimitError")] * 1000)
    runner = CaseRunner(PlatformSettings(simulator_root=SIMULATOR_ROOT, max_agent_attempts=1),
                        EvaluationDispatcher(), lambda platform, c: down)  # type: ignore[arg-type,return-value]
    result = asyncio.run(runner.run(case))

    assert result.final_status == "ESCALATED"  # what used to look like the expected outcome
    assert result.infrastructure_errors.get("OpenAIRateLimitError", 0) >= 1
    assert result.scores == {} and not result.failures

    gates = {g.name: g for g in evaluate_gates([result], EvalSettings())}
    assert not gates["infrastructure_error_count"].passed and not all_passed(list(gates.values()))
    assert has_infrastructure_errors([result])
    report = format_report([result], list(gates.values()))
    assert "NOT EVALUATED" in report and "RESULT: INCOMPLETE" in report and "all gates passed" not in report
