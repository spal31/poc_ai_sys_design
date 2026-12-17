"""RCA Agent: correlates findings into an evidence-linked report; code validates it."""

import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from agents import prompts
from agents.outputs import RcaDraft
from agents.runner import AgentRunner, AgentSpec, log_excerpt
from bootstrap import Platform
from contracts import agents
from contracts.rca import RcaReport

SPEC = AgentSpec(agents.RCA, prompts.RCA, ("memory",))

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RcaOutcome:
    status: Literal["validated", "rejected", "failed"]
    report: RcaReport | None = None
    issues: tuple[str, ...] = ()


class RcaAgent:
    def __init__(
        self, platform: Platform, runner: AgentRunner, clock: Callable[[], datetime]
    ) -> None:
        self._platform = platform
        self._runner = runner
        self._clock = clock

    async def analyse(
        self,
        incident_id: str,
        *,
        required_categories: Collection[str],
        trace_id: str,
        feedback: str = "",
    ) -> RcaOutcome:
        outcome = await self._analyse(
            incident_id, required_categories=required_categories, trace_id=trace_id, feedback=feedback
        )
        report = outcome.report
        logger.info(
            "rca_result incident_id=%s trace_id=%s status=%s confidence=%s findings=%s evidence=%s "
            "issues=%s root_cause=%r",
            incident_id, trace_id, outcome.status,
            report.confidence if report else None,
            len(report.supporting_finding_ids) if report else 0,
            len(report.supporting_evidence) if report else 0,
            list(outcome.issues),
            log_excerpt(report.root_cause) if report else None,
        )
        return outcome

    async def _analyse(
        self,
        incident_id: str,
        *,
        required_categories: Collection[str],
        trace_id: str,
        feedback: str = "",
    ) -> RcaOutcome:
        result = await self._runner.run(
            SPEC,
            incident_id=incident_id,
            task="Correlate findings and determine root cause",
            output_model=RcaDraft,
            extra_instructions=feedback,
            trace_id=trace_id,
        )
        if not result.ok or not isinstance(result.output, RcaDraft):
            code = result.failure.code.value if result.failure else "invalid_output"
            return RcaOutcome("failed", issues=(code,))
        draft = result.output
        metadata = await self._platform.active.get_metadata(incident_id)
        if metadata is None:
            return RcaOutcome("failed", issues=("context_unavailable",))

        # Evidence must come from this run's tools or from findings already validated.
        findings = await self._platform.active.list_findings(incident_id)
        grounded = set(result.evidence_ids) | {r for f in findings for r in f.evidence_refs}
        ungrounded = [f"ungrounded_evidence:{e}" for e in draft.supporting_evidence if e not in grounded]
        if ungrounded:
            return RcaOutcome("rejected", issues=tuple(ungrounded))

        report = RcaReport(
            rca_id=f"RCA-{incident_id}",
            incident_id=incident_id,
            service=metadata.service,
            root_cause=draft.root_cause,
            supporting_finding_ids=draft.supporting_finding_ids,
            supporting_evidence=draft.supporting_evidence,
            rejected_hypotheses=draft.rejected_hypotheses,
            acknowledged_contradictions=draft.acknowledged_contradictions,
            confidence=draft.confidence,
            created_at=self._clock(),
        )
        # Confidence never promotes an RCA: the deterministic guardrail decides.
        checked, validation = await self._platform.memory_service.validate_and_store_rca(
            report, required_categories=required_categories
        )
        if not validation.valid:
            return RcaOutcome("rejected", checked, validation.issues)
        return RcaOutcome("validated", checked)
