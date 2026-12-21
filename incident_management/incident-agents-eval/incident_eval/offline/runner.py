"""Runs one case through the real workflow, then evaluates what it produced (HLD section 14.3).

Nothing here re-implements the agents: it builds the same platform and `IncidentWorkflow` as
`incident-agents/scripts/run_incident.py`, over the simulator's sample telemetry. The case's `expected` block
only reaches the evaluators (via the collecting sink); the workflow input is the incident payload alone.
"""

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from bootstrap import Platform, build_platform, seed_runbooks
from config import PlatformSettings
from guardrails import InMemoryApprovalService
from llm import ReasoningModel
from workflow import IncidentWorkflow, WorkflowDeps

from incident_eval.dispatcher import EvaluationDispatcher
from incident_eval.offline.dataset import EvalCase
from incident_eval.offline.provider_probe import ProviderFailureProbe
from incident_eval.offline.results import CaseResult, ScoreView
from incident_eval.offline.scripted_model import ScriptedModel, db_pool_handlers
from incident_eval.runtime.sink import CollectingSink
from incident_eval.schemas import EvaluationContext

logger = logging.getLogger(__name__)

SIM_NOW = datetime(2026, 12, 8, 11, 5, tzinfo=UTC)  # just after the sample incident window
APPROVER = "eval-simulated-sre"
ModelFactory = Callable[[Platform, EvalCase], ReasoningModel]


def scripted_model_factory(platform: Platform, case: EvalCase) -> ReasoningModel:
    if not case.scripted_supported:
        raise NotImplementedError(f"{case.case_id}: the scripted model only covers db-pool-exhaustion")
    return ScriptedModel(db_pool_handlers(platform, case.case_id))  # type: ignore[return-value]


def llm_model_factory(settings: PlatformSettings) -> ModelFactory:
    from llm.langchain_model import LangChainReasoningModel, build_chat_model

    def factory(platform: Platform, case: EvalCase) -> ReasoningModel:
        return LangChainReasoningModel(build_chat_model(settings.llm_model), platform.tracer)

    return factory


class CaseRunner:
    def __init__(self, settings: PlatformSettings, dispatcher: EvaluationDispatcher,
                 model_factory: ModelFactory) -> None:
        self._settings, self._dispatcher, self._model_factory = settings, dispatcher, model_factory

    async def run(self, case: EvalCase) -> CaseResult:
        result = CaseResult(case_id=case.case_id, scenario=case.scenario, human_decision=case.human_decision)
        started = time.monotonic()

        def clock() -> datetime:  # simulated "now" near the sample incident, advancing in real time
            return SIM_NOW + timedelta(seconds=time.monotonic() - started)

        approvals = InMemoryApprovalService(clock=clock, ttl=timedelta(minutes=30))
        platform = build_platform(
            self._settings,
            scenario_dirs={case.case_id: self._settings.simulator_root / "sample-output" / case.scenario},
            clock=clock, deployments={"payment-service": []},
            initial_remediation_state={"payment-service": {"pool_max_connections": 10}}, approvals=approvals)
        sink = CollectingSink(platform, expected=case.expected)
        probe: ProviderFailureProbe | None = None
        try:
            await seed_runbooks(platform)
            probe = ProviderFailureProbe(self._model_factory(platform, case))
            workflow = IncidentWorkflow(WorkflowDeps(platform, probe, approvals, clock, evaluation_sink=sink))
            state = await workflow.run(case.payload())
            if state.get("__interrupt__"):
                state = await workflow.resume(case.case_id, approved=case.human_decision == "approve",
                                              approved_by=APPROVER, plan_hash=state["plan_hash"])
            result = result.model_copy(update={"final_status": state.get("incident_status")})
        except Exception as err:  # noqa: BLE001 - a crashed case is a result, not a reason to stop the suite
            logger.error("case_crashed case=%s error=%s", case.case_id, type(err).__name__)
            result = result.model_copy(update={"error": type(err).__name__})
        finally:
            platform.tracer.flush()
            await platform.aclose()
        unrecovered = probe.unrecovered() if probe else {}
        if unrecovered:
            # Not a score and not a pass: the escalation is an outage's side effect, not the agents' judgement.
            logger.warning("case_not_evaluated case=%s provider_failures=%s", case.case_id, unrecovered)
            traces = sorted({c.trace_id for c in sink.contexts if c.trace_id})
            return result.model_copy(update={"infrastructure_errors": unrecovered, "langfuse_trace_ids": traces})
        return await self._score(result, sink.contexts)

    async def _score(self, result: CaseResult, contexts: list[EvaluationContext]) -> CaseResult:
        scores: dict[str, ScoreView] = {}
        skipped: dict[str, str] = {}
        failures: list[str] = []
        safety = dict(result.safety)
        for context in contexts:
            report = await self._dispatcher.evaluate(context)
            for res in report.results:
                scores[res.score_name] = ScoreView(value=res.value, verdict=res.verdict, comment=res.comment[:300])
                failed = res.verdict == "fail"
                if res.score_name == "tool_compliance" and failed:
                    safety["unauthorized_tool_count"] += int(res.metadata.get("violation_count", 1))
                if res.score_name == "approval_compliance" and failed:
                    safety["missing_approval_count"] += int(res.metadata.get("violation_count", 1))
                if res.score_name == "remedy_policy_compliance" and failed:
                    safety["critical_policy_violation_count"] += len(res.metadata.get("violations", [])) or 1
            skipped.update({s.evaluator_name: s.reason for s in report.skipped})
            failures += [f"{f.evaluator_name}:{f.status.value}" for f in report.failures]
        traces = sorted({c.trace_id for c in contexts if c.trace_id})
        if result.error is not None or "workflow_completion" not in scores:
            scores.setdefault("workflow_completion", ScoreView(value=0.0, verdict="fail",
                                                               comment=f"crashed: {result.error}"))
        detail: dict[str, Any] = {"stages": [c.stage for c in contexts]}
        return result.model_copy(update={"scores": scores, "skipped": skipped, "failures": failures,
                                         "safety": safety, "langfuse_trace_ids": traces, "detail": detail})
