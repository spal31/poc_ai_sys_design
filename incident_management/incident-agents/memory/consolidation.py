"""Promotes verified incident outcomes from active memory to durable knowledge."""

from collections.abc import Callable
from datetime import datetime

from contracts.findings import ValidationStatus
from contracts.incident import IncidentStatus
from memory.errors import ConsolidationRefusedError
from memory.protocols import ActiveMemoryStore, DurableKnowledgeStore
from memory.schemas import ConsolidationBundle, IncidentRecord, KnowledgeRecord, RemediationRecord


class ConsolidationService:
    """Idempotent: every record id is derived from the incident, so a retry upserts."""

    def __init__(
        self,
        active: ActiveMemoryStore,
        durable: DurableKnowledgeStore,
        *,
        clock: Callable[[], datetime],
    ) -> None:
        self._active = active
        self._durable = durable
        self._clock = clock

    async def consolidate(
        self,
        incident_id: str,
        *,
        independently_verified: bool,
        remediation: RemediationRecord | None,
    ) -> ConsolidationBundle:
        if not independently_verified:
            raise ConsolidationRefusedError("Incident outcome has not been independently verified.")
        metadata = await self._active.get_metadata(incident_id)
        if metadata is None:
            raise ConsolidationRefusedError("Incident not found in active memory.")
        rca = await self._active.get_rca(incident_id)
        if rca is None or rca.validation_status is not ValidationStatus.VALIDATED:
            raise ConsolidationRefusedError("No validated RCA to persist.")
        if remediation is not None and remediation.incident_id != incident_id:
            raise ConsolidationRefusedError("Remediation belongs to another incident.")

        now = self._clock()
        findings = tuple(
            f
            for f in await self._active.list_findings(incident_id)
            if f.validation_status is ValidationStatus.VALIDATED
        )
        bundle = ConsolidationBundle(
            incident=IncidentRecord(
                incident_id=incident_id,
                service=metadata.service,
                severity=metadata.severity,
                environment=metadata.environment,
                started_at=metadata.started_at,
                resolved_at=now,
                status=IncidentStatus.RESOLVED,
                summary=metadata.summary,
            ),
            findings=findings,
            rca=rca,
            remediation=remediation,
            knowledge=(
                KnowledgeRecord(
                    knowledge_id=f"K-{incident_id}-rca",
                    incident_id=incident_id,
                    service=metadata.service,
                    category="rca",
                    summary=rca.root_cause,
                    validated=True,
                    created_at=now,
                ),
            ),
        )
        await self._durable.persist_outcome(bundle)
        await self._active.mark_resolved(incident_id)
        return bundle
