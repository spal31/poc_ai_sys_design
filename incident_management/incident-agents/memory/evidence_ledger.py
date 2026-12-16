"""Per-incident record of evidence returned by tools in this run.

Agent findings and RCA may cite only evidence that exists here, so a model
cannot invent a reference.
"""

import logging
from collections import OrderedDict

from contracts.evidence import UntrustedEvidence

logger = logging.getLogger(__name__)

MAX_EVIDENCE_PER_INCIDENT = 5000
MAX_INCIDENTS = 1000


class InMemoryEvidenceLedger:
    """Bounded: least recently used incidents are evicted. Durable storage replaces this later."""

    def __init__(self) -> None:
        self._by_incident: OrderedDict[str, dict[str, UntrustedEvidence]] = OrderedDict()

    async def record(self, evidence: UntrustedEvidence) -> bool:
        table = self._by_incident.pop(evidence.incident_id, {})
        self._by_incident[evidence.incident_id] = table
        while len(self._by_incident) > MAX_INCIDENTS:
            self._by_incident.popitem(last=False)
        if evidence.evidence_id in table:
            return True  # first write wins; ids are content-derived, so this is a repeat
        if len(table) >= MAX_EVIDENCE_PER_INCIDENT:
            logger.warning("evidence_ledger_full incident_id=%s", evidence.incident_id)
            return False
        table[evidence.evidence_id] = evidence
        return True

    async def exists(self, incident_id: str, evidence_id: str) -> bool:
        return evidence_id in self._by_incident.get(incident_id, {})

    async def get(self, incident_id: str, evidence_id: str) -> UntrustedEvidence | None:
        return self._by_incident.get(incident_id, {}).get(evidence_id)

    async def list(self, incident_id: str) -> list[UntrustedEvidence]:
        items = self._by_incident.get(incident_id, {}).values()
        return sorted(items, key=lambda e: (e.timestamp, e.evidence_id))
