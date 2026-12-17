"""In-memory DurableKnowledgeStore with PostgreSQL semantics.

Mirrors the PostgreSQL contract: validated-only search, idempotent upserts and
atomic multi-record writes. Lexical relevance stands in for pgvector distance.
"""

import heapq

from contracts.findings import AgentFinding, ValidationStatus
from contracts.rca import RcaReport, RejectedHypothesis
from memory.schemas import (
    ConsolidationBundle,
    IncidentRecord,
    KnowledgeRecord,
    RemediationRecord,
    RunbookRecord,
)
from memory.similarity import relevance_to, tokens


class InMemoryDurableKnowledge:
    def __init__(self) -> None:
        self._incidents: dict[str, IncidentRecord] = {}
        self._findings: dict[str, AgentFinding] = {}
        self._rcas: dict[str, RcaReport] = {}
        self._remediations: dict[str, RemediationRecord] = {}
        self._knowledge: dict[str, KnowledgeRecord] = {}
        self._runbooks: dict[str, RunbookRecord] = {}

    async def get_incident(self, incident_id: str) -> IncidentRecord | None:
        return self._incidents.get(incident_id)

    async def search_knowledge(
        self, *, service: str, category: str | None, query: str, limit: int, exclude_incident_id: str
    ) -> list[KnowledgeRecord]:
        candidates = [
            record
            for record in self._knowledge.values()
            if record.validated
            and record.service == service
            and (category is None or record.category == category)
            and record.incident_id != exclude_incident_id
        ]
        query_tokens = tokens(query)
        return heapq.nsmallest(
            limit, candidates, key=lambda r: (-relevance_to(query_tokens, r.summary), r.knowledge_id)
        )

    async def search_rca(
        self, *, service: str, query: str, limit: int, exclude_incident_id: str
    ) -> list[RcaReport]:
        candidates = [
            rca
            for rca in self._rcas.values()
            if rca.validation_status is ValidationStatus.VALIDATED
            and rca.service == service
            and rca.incident_id != exclude_incident_id
        ]
        query_tokens = tokens(query)
        return heapq.nsmallest(
            limit, candidates, key=lambda r: (-relevance_to(query_tokens, r.root_cause), r.rca_id)
        )

    async def rejected_hypotheses(
        self, *, service: str, limit: int, exclude_incident_id: str
    ) -> list[RejectedHypothesis]:
        found: list[RejectedHypothesis] = []
        for rca in self._rcas.values():
            if rca.service == service and rca.incident_id != exclude_incident_id:
                found.extend(rca.rejected_hypotheses)
        return found[:limit]

    async def search_runbooks(
        self, *, service: str | None, query: str, limit: int
    ) -> list[RunbookRecord]:
        candidates = [
            rb for rb in self._runbooks.values() if service is None or service in rb.services
        ]
        # Title and id matches count double: bodies share generic words across runbooks.
        query_tokens = tokens(query)
        return heapq.nsmallest(
            limit,
            candidates,
            key=lambda rb: (
                -(
                    2 * relevance_to(query_tokens, f"{rb.title} {rb.runbook_id}")
                    + relevance_to(query_tokens, rb.body)
                ),
                rb.runbook_id,
            ),
        )

    async def remediation_history(
        self, *, service: str, action_type: str | None, limit: int
    ) -> list[RemediationRecord]:
        records = [
            r
            for r in self._remediations.values()
            if r.service == service and (action_type is None or r.action_type == action_type)
        ]
        records.sort(key=lambda r: (r.created_at, r.remediation_id), reverse=True)
        return records[:limit]

    async def upsert_runbook(self, runbook: RunbookRecord) -> None:
        self._runbooks[runbook.runbook_id] = runbook

    async def persist_outcome(self, bundle: ConsolidationBundle) -> None:
        """Stage every write, then commit together so a failure leaves nothing partial."""
        staged_incidents = {**self._incidents, bundle.incident.incident_id: bundle.incident}
        staged_findings = {
            **self._findings,
            **{f.finding_id: f for f in bundle.findings},
        }
        staged_rcas = {**self._rcas, bundle.rca.rca_id: bundle.rca}
        staged_remediations = dict(self._remediations)
        if bundle.remediation is not None:
            staged_remediations[bundle.remediation.remediation_id] = bundle.remediation
        staged_knowledge = {
            **self._knowledge,
            **{k.knowledge_id: k for k in bundle.knowledge},
        }
        self._incidents = staged_incidents
        self._findings = staged_findings
        self._rcas = staged_rcas
        self._remediations = staged_remediations
        self._knowledge = staged_knowledge
