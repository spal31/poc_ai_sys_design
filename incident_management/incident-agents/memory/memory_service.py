"""Memory Service: validated writes of agent findings, summaries and RCA."""

import hashlib
from collections.abc import Callable, Collection
from datetime import datetime

from contracts.findings import AgentFinding, FindingCategory, ValidationStatus
from contracts.rca import RcaReport
from guardrails.agent_output_guardrail import AgentOutputGuardrail, ValidationReport
from guardrails.redaction import redact_text
from memory.errors import FindingRejectedError, VersionConflictError
from memory.protocols import ActiveMemoryStore
from memory.schemas import VersionedText

DETERMINISTIC_REVIEWER = "guardrail:deterministic"


def make_finding_id(incident_id: str, agent_id: str, category: str, observation: str) -> str:
    """Stable id so a retried save is idempotent."""
    digest = hashlib.sha256(f"{incident_id}|{agent_id}|{category}|{observation}".encode()).hexdigest()
    return f"F-{digest[:12]}"


class MemoryService:
    def __init__(
        self,
        active: ActiveMemoryStore,
        guardrail: AgentOutputGuardrail,
        *,
        clock: Callable[[], datetime],
    ) -> None:
        self._active = active
        self._guardrail = guardrail
        self._clock = clock

    async def save_finding(
        self,
        *,
        agent_id: str,
        incident_id: str,
        service: str,
        category: FindingCategory,
        observation: str,
        evidence_refs: list[str],
        confidence: float,
        contradicts: list[str],
    ) -> AgentFinding:
        """Validate then store. `agent_id` and `incident_id` come from trusted context."""
        if await self._active.get_metadata(incident_id) is None:
            raise FindingRejectedError(("unknown_incident",))
        observation = redact_text(observation)
        draft = AgentFinding(
            finding_id=make_finding_id(incident_id, agent_id, category, observation),
            incident_id=incident_id,
            agent_id=agent_id,
            service=service,
            category=category,
            observation=observation,
            evidence_refs=evidence_refs,
            confidence=confidence,
            contradicts=contradicts,
            created_at=self._clock(),
        )
        report = await self._guardrail.validate_finding(draft)
        if not report.valid:
            raise FindingRejectedError(report.issues)
        validated = draft.model_copy(update={"validation_status": ValidationStatus.VALIDATED})
        try:
            stored = await self._active.put_finding(validated)
        except VersionConflictError:
            # Same id = same incident, agent, category and text. A model that saves through the
            # tool and again in its final answer writes the same finding at a later clock time.
            return await self._stored_duplicate(validated)
        await self._active.append_event(
            incident_id, "finding_saved", {"finding_id": stored.finding_id, "agent_id": agent_id}
        )
        return stored

    async def _stored_duplicate(self, finding: AgentFinding) -> AgentFinding:
        """The stored finding if it differs from `finding` only in `created_at`, else the conflict."""
        for existing in await self._active.list_findings(finding.incident_id):
            if existing.finding_id != finding.finding_id:
                continue
            if existing.model_copy(update={"created_at": finding.created_at}) == finding:
                return existing
        raise VersionConflictError("A different finding already exists with this id.")

    async def save_agent_summary(
        self, *, agent_id: str, incident_id: str, text: str, expected_version: int
    ) -> VersionedText:
        return await self._active.set_agent_summary(
            agent_id, incident_id, redact_text(text), expected_version
        )

    async def validate_and_store_rca(
        self, rca: RcaReport, *, required_categories: Collection[str]
    ) -> tuple[RcaReport, ValidationReport]:
        """Mark the RCA validated or rejected. Only validated RCA reaches active memory."""
        findings = await self._active.list_findings(rca.incident_id)
        report = await self._guardrail.validate_rca(
            rca, findings, required_categories=required_categories
        )
        if not report.valid:
            return rca.model_copy(update={"validation_status": ValidationStatus.REJECTED}), report
        validated = rca.model_copy(
            update={
                "validation_status": ValidationStatus.VALIDATED,
                "reviewed_by": DETERMINISTIC_REVIEWER,
            }
        )
        await self._active.put_rca(validated)
        await self._active.append_event(rca.incident_id, "rca_validated", {"rca_id": rca.rca_id})
        return validated, report
