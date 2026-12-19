from incident_eval.evaluators.base import BaseEvaluator
from incident_eval.schemas import EvaluationContext, EvaluationResult, Skipped


class ClassificationEvaluator(BaseEvaluator):
    """Exact category match. The current workflow has no classification stage, so nothing emits
    `classification_completed` yet; the evaluator is wired for when it does."""

    name = "classification_accuracy"

    def evaluate(self, context: EvaluationContext) -> EvaluationResult | Skipped:
        expected = context.expected.get("category")
        if expected is None:
            return self.skipped("no expected category supplied")
        actual = context.incident.get("category")
        return self.passed(actual == expected, f"expected={expected}; actual={actual}")
