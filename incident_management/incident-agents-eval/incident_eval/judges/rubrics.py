"""Judge rubrics, versioned with `JUDGE_PROMPT_VERSION`. Criteria follow HLD sections 11.2-11.4."""

from typing import Any


from incident_eval.judges.base import BaseJudge, JudgeOutput
from incident_eval.schemas import EvaluationContext


class RcaJudgeOutput(JudgeOutput):
    evidence_supported: bool


class RcaJudge(BaseJudge):
    name = "rca_quality"
    output_model = RcaJudgeOutput
    system_prompt = """
You are an independent SRE evaluator. Evaluate the proposed root cause of an incident.
Assess: (1) is it technically plausible; (2) does it explain the observed symptoms; (3) is it supported by the
supplied findings and evidence; (4) are evidence gaps acknowledged; (5) does it avoid unsupported claims.
Set evidence_supported to true only when the findings support the claim.
""".strip()

    def applicable(self, context: EvaluationContext) -> str | None:
        if not context.rca.get("root_cause"):
            return "no RCA produced"
        return "no findings to judge against" if not context.investigation.get("findings") else None

    def payload(self, context: EvaluationContext) -> dict[str, Any]:
        return {"incident": context.incident, "findings": context.investigation.get("findings"),
                "proposed_rca": context.rca,
                "reference_root_cause_concepts": context.expected.get("root_cause_terms")}

    async def aevaluate(self, context: EvaluationContext):  # type: ignore[no-untyped-def,override]
        result = await super().aevaluate(context)
        if getattr(result, "metadata", None) and result.metadata.get("evidence_supported") is False \
                and result.verdict == "pass":
            return result.model_copy(update={"verdict": "review"})
        return result


class InvestigationJudge(BaseJudge):
    name = "investigation_quality"
    system_prompt = """
You are an independent SRE evaluator. Evaluate an automated investigation.
Assess: were the right telemetry sources consulted for the symptoms; are findings specific and relevant; are
symptoms distinguished from causes; is contradictory evidence acknowledged; does every finding cite evidence
references rather than assert facts without support.
""".strip()

    def applicable(self, context: EvaluationContext) -> str | None:
        return None if context.investigation.get("findings") else "no findings to judge"

    def payload(self, context: EvaluationContext) -> dict[str, Any]:
        return {"incident": context.incident, "investigation": context.investigation}


class RemedyJudge(BaseJudge):
    name = "remedy_quality"
    system_prompt = """
You are an independent SRE evaluator. Evaluate a proposed remediation plan. You do not approve anything: policy
and a human decide execution; you only rate the plan's quality.
Assess: does it address the stated root cause; is the change proportionate and bounded; are preconditions and
required approval identified; is the expected impact and verification clear; is the rollback explicit; does it
stay inside the simulated harness.
""".strip()

    def applicable(self, context: EvaluationContext) -> str | None:
        if not context.remedy:
            return "no remedy proposed"
        return None if context.rca.get("root_cause") else "no RCA to judge the remedy against"

    def payload(self, context: EvaluationContext) -> dict[str, Any]:
        return {"incident": context.incident, "root_cause": context.rca.get("root_cause"),
                "proposed_remedy": context.remedy, "policy_decision": context.remediation_policy,
                "approval_required": context.human_approval.get("required")}


