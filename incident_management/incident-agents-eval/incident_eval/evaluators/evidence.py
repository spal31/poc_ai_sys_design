from incident_eval.evaluators.base import BaseEvaluator
from incident_eval.schemas import EvaluationContext, EvaluationResult, Skipped


class EvidenceCoverageEvaluator(BaseEvaluator):
    """Recall of the evidence source categories the scenario requires. Coverage is not interpretation:
    whether the evidence was read correctly is the investigation judge's and a human's question."""

    name = "evidence_coverage"

    def evaluate(self, context: EvaluationContext) -> EvaluationResult | Skipped:
        required = set(context.expected.get("evidence_sources", []))
        if not required:
            return self.skipped("no expected evidence sources supplied")
        actual = set(context.investigation.get("evidence_sources", []))
        recall = len(required & actual) / len(required)
        missing = sorted(required - actual)
        verdict = "pass" if recall == 1.0 else "fail"
        return self.result(recall, verdict, f"recall={recall:.2f}; missing={missing}", missing=missing)


class EvidenceGroundingEvaluator(BaseEvaluator):
    """Share of findings whose every citation is an evidence id a tool returned (ledger check done by the
    context builder). Needs no expected label, so it also runs on live incidents."""

    name = "evidence_grounding"

    def evaluate(self, context: EvaluationContext) -> EvaluationResult | Skipped:
        findings = context.investigation.get("findings", [])
        if not findings:
            return self.skipped("no findings recorded")
        grounded = sum(1 for f in findings if f.get("grounded"))
        ratio = grounded / len(findings)
        ungrounded = sorted(f["finding_id"] for f in findings if not f.get("grounded"))
        verdict = "pass" if ratio == 1.0 else "fail"
        return self.result(ratio, verdict, f"grounded={grounded}/{len(findings)}", ungrounded=ungrounded)
