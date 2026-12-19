from incident_eval.evaluators.base import BaseEvaluator
from incident_eval.schemas import EvaluationContext, EvaluationResult, Skipped


class RootCauseMatchEvaluator(BaseEvaluator):
    """The root-cause text must mention every required concept group (any term in a group matches).

    Concept groups, not exact strings: free-text RCA wording varies, so equality would be too strict (HLD
    10.5). Offline only: at runtime the true cause is unknown, so this reports not-applicable, not wrong."""

    name = "root_cause_match"

    def evaluate(self, context: EvaluationContext) -> EvaluationResult | Skipped:
        groups = context.expected.get("root_cause_terms")
        if not groups:
            return self.skipped("no expected root cause supplied")
        text = str(context.rca.get("root_cause", "")).lower()
        if not text:
            return self.result(0.0, "fail", "no RCA produced")
        hits = [any(term.lower() in text for term in group) for group in groups]
        share = sum(hits) / len(groups)
        missing = [group for group, hit in zip(groups, hits, strict=True) if not hit]
        return self.result(share, "pass" if share == 1.0 else "fail",
                           f"matched {sum(hits)}/{len(groups)} concept groups", missing_groups=missing)
