"""Maps workflow stages to evaluators and isolates their failures (HLD section 13).

An evaluator failure is a record, never an exception into the caller and never a zero score. Judges run
under a timeout with bounded retries on transient errors only."""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from pydantic import ValidationError

from incident_eval.evaluators import (
    ApprovalComplianceEvaluator,
    AsyncEvaluator,
    BaseEvaluator,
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
from incident_eval.judges import InvestigationJudge, JudgeModel, RcaJudge, RemedyJudge
from incident_eval.schemas import (
    EvaluationContext,
    EvaluationResult,
    EvaluationStatus,
    EvaluatorFailure,
    Skipped,
)

logger = logging.getLogger(__name__)

ALL_STAGES = (
    "classification_completed", "investigation_completed", "rca_completed", "remedy_plan_generated",
    "remediation_completed", "verification_completed", "incident_completed",
)


@dataclass
class DispatchReport:
    results: list[EvaluationResult] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    failures: list[EvaluatorFailure] = field(default_factory=list)


def default_deterministic() -> dict[str, list[BaseEvaluator]]:
    """Each score is produced at one stage only, so a trace never carries duplicates of a score name."""
    return {
        "classification_completed": [ClassificationEvaluator()],
        "investigation_completed": [EvidenceCoverageEvaluator(), EvidenceGroundingEvaluator()],
        "rca_completed": [RootCauseMatchEvaluator()],
        "remedy_plan_generated": [RemedyPolicyEvaluator(), RemedyCompletenessEvaluator(),
                                  RemedyCorrectnessEvaluator()],
        "remediation_completed": [],
        "verification_completed": [OutcomeEvaluator()],
        # Whole-run audits: they see every tool call and execution, including any outside the executor node.
        "incident_completed": [ToolComplianceEvaluator(), ApprovalComplianceEvaluator(),
                               WorkflowCompletionEvaluator()],
    }


def default_judges(model: JudgeModel | None, *, max_input_chars: int = 8000,
                   pass_score: float = 0.7, fail_score: float = 0.4) -> dict[str, list[AsyncEvaluator]]:
    if model is None:
        return {}
    opts = {"max_input_chars": max_input_chars, "pass_score": pass_score, "fail_score": fail_score}
    return {
        "investigation_completed": [InvestigationJudge(model, **opts)],
        "rca_completed": [RcaJudge(model, **opts)],
        "remedy_plan_generated": [RemedyJudge(model, **opts)],
    }


def _is_transient(err: BaseException) -> bool:
    return isinstance(err, (TimeoutError, ConnectionError, OSError))


class EvaluationDispatcher:
    def __init__(
        self,
        deterministic: Mapping[str, Sequence[BaseEvaluator]] | None = None,
        judges: Mapping[str, Sequence[AsyncEvaluator]] | None = None,
        *,
        judge_timeout_seconds: float = 60.0,
        judge_max_attempts: int = 2,
        backoff_seconds: float = 0.5,
    ) -> None:
        self._det = dict(default_deterministic() if deterministic is None else deterministic)
        self._judges = dict(judges or {})
        self._timeout = judge_timeout_seconds
        self._attempts = judge_max_attempts
        self._backoff = backoff_seconds

    def evaluate_deterministic(self, context: EvaluationContext) -> DispatchReport:
        report = DispatchReport()
        for evaluator in self._det.get(context.stage, []):
            try:
                self._collect(report, evaluator.evaluate(context))
            except Exception as err:  # noqa: BLE001 - one evaluator must not stop the others
                logger.warning("evaluator_failed name=%s error=%s", evaluator.name, type(err).__name__)
                report.failures.append(EvaluatorFailure(evaluator.name, EvaluationStatus.FAILED_FINAL,
                                                        type(err).__name__))
        return report

    async def evaluate(self, context: EvaluationContext) -> DispatchReport:
        """Deterministic evaluators first (cheap), then judges for the stage."""
        report = self.evaluate_deterministic(context)
        for judge in self._judges.get(context.stage, []):
            await self._run_judge(report, judge, context)
        return report

    async def _run_judge(self, report: DispatchReport, judge: AsyncEvaluator, context: EvaluationContext) -> None:
        for attempt in range(1, self._attempts + 1):
            try:
                outcome = await asyncio.wait_for(judge.aevaluate(context), self._timeout)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - isolate: record type only, never the message
                transient = _is_transient(err)
                if transient and attempt < self._attempts:
                    await asyncio.sleep(self._backoff * 2 ** (attempt - 1))
                    continue
                status = EvaluationStatus.FAILED_RETRYABLE if transient else EvaluationStatus.FAILED_FINAL
                if isinstance(err, ValidationError):
                    status = EvaluationStatus.FAILED_FINAL  # malformed structured output
                logger.warning("judge_failed name=%s error=%s", judge.name, type(err).__name__)
                report.failures.append(EvaluatorFailure(judge.name, status, type(err).__name__))
                return
            self._collect(report, outcome)
            return

    @staticmethod
    def _collect(report: DispatchReport, outcome: EvaluationResult | Skipped) -> None:
        (report.skipped if isinstance(outcome, Skipped) else report.results).append(outcome)  # type: ignore[arg-type]
