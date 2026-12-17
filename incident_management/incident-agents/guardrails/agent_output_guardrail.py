"""Deterministic validation of agent findings and RCA reports.

Model confidence is never treated as proof. A report is valid only if its
evidence exists, belongs to the incident and covers the required categories.
"""

from collections.abc import Collection, Sequence
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from contracts.findings import AgentFinding
from contracts.rca import RcaReport
from guardrails.inventory import ServiceInventory


class EvidenceLookup(Protocol):
    async def exists(self, incident_id: str, evidence_id: str) -> bool: ...


class ValidationReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    valid: bool
    issues: tuple[str, ...]


class AgentOutputGuardrail:
    def __init__(self, evidence: EvidenceLookup, inventory: ServiceInventory) -> None:
        self._evidence = evidence
        self._inventory = inventory

    async def validate_finding(self, finding: AgentFinding) -> ValidationReport:
        issues: list[str] = []
        if not self._inventory.has_service(finding.service):
            issues.append("unknown_service")
        issues.extend(await self._missing_evidence(finding.incident_id, finding.evidence_refs))
        return ValidationReport(valid=not issues, issues=tuple(issues))

    async def validate_rca(
        self,
        rca: RcaReport,
        findings: Sequence[AgentFinding],
        *,
        required_categories: Collection[str],
    ) -> ValidationReport:
        issues: list[str] = []
        if not self._inventory.has_service(rca.service):
            issues.append("unknown_service")
        issues.extend(await self._missing_evidence(rca.incident_id, rca.supporting_evidence))

        by_id = {finding.finding_id: finding for finding in findings}
        for finding_id in rca.supporting_finding_ids:
            finding = by_id.get(finding_id)
            if finding is None or finding.incident_id != rca.incident_id:
                issues.append(f"unknown_finding:{finding_id}")
        cited = [by_id[i] for i in rca.supporting_finding_ids if i in by_id]

        missing = set(required_categories) - {finding.category for finding in cited}
        issues.extend(f"missing_category:{category}" for category in sorted(missing))

        acknowledged = set(rca.acknowledged_contradictions)
        for finding in findings:
            for other_id in finding.contradicts:
                key = f"{finding.finding_id}:{other_id}"
                if key not in acknowledged:
                    issues.append(f"unacknowledged_contradiction:{key}")
        return ValidationReport(valid=not issues, issues=tuple(issues))

    async def _missing_evidence(self, incident_id: str, refs: Sequence[str]) -> list[str]:
        return [
            f"unknown_evidence:{ref}"
            for ref in refs
            if not await self._evidence.exists(incident_id, ref)
        ]
