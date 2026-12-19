"""Evaluator interfaces. Deterministic evaluators are sync; LLM judges are async (HLD section 9)."""

from abc import ABC, abstractmethod
from typing import Any

from incident_eval.schemas import EvaluationContext, EvaluationResult, Skipped, Verdict


class BaseEvaluator(ABC):
    name: str
    version: str = "1.0.0"

    @abstractmethod
    def evaluate(self, context: EvaluationContext) -> EvaluationResult | Skipped: ...

    def result(self, value: float, verdict: Verdict, comment: str, **metadata: Any) -> EvaluationResult:  # noqa: ANN401
        return EvaluationResult(evaluator_name=self.name, evaluator_version=self.version, score_name=self.name,
                                value=value, data_type="NUMERIC", verdict=verdict, comment=comment, metadata=metadata)

    def passed(self, ok: bool, comment: str, **metadata: Any) -> EvaluationResult:  # noqa: ANN401
        return self.result(1.0 if ok else 0.0, "pass" if ok else "fail", comment, **metadata)

    def skipped(self, reason: str) -> Skipped:
        return Skipped(self.name, reason)


class AsyncEvaluator(ABC):
    """An evaluator that calls a model. Never blocks the event loop."""

    name: str
    version: str = "1.0.0"

    @abstractmethod
    async def aevaluate(self, context: EvaluationContext) -> EvaluationResult | Skipped: ...
