"""Durable-knowledge retrieval. Always scoped to the incident's service and validated only."""

from collections.abc import Awaitable, Callable

from context_engine.context_schemas import ContextItem
from contracts.incident import IncidentMetadata
from guardrails.injection import looks_like_injection
from memory.protocols import DurableKnowledgeStore

HISTORY_LIMIT = 3
RUNBOOK_LIMIT = 2
OUTCOME_LIMIT = 5
_RUNBOOK_EXCERPT_CHARS = 1200

Retriever = Callable[[IncidentMetadata, str], Awaitable[list[ContextItem]]]


class PostgresKnowledgeRetriever:
    def __init__(self, durable: DurableKnowledgeStore) -> None:
        self._durable = durable
        self._handlers: dict[str, Retriever] = {
            "similar_incidents": self._similar(None),
            "historical_metric_patterns": self._similar("rca", hint="metrics"),
            "validated_rca": self._rca(None),
            "validated_metric_rca": self._rca("metrics"),
            "rejected_hypotheses": self._rejected,
            "relevant_runbooks": self._runbooks(None),
            "rollback_procedures": self._runbooks("rollback"),
            "remediation_outcomes": self._outcomes,
        }

    @property
    def supported_types(self) -> frozenset[str]:
        return frozenset(self._handlers)

    async def retrieve(
        self, retrieval_type: str, metadata: IncidentMetadata, task: str
    ) -> list[ContextItem]:
        return await self._handlers[retrieval_type](metadata, task)

    def _similar(self, category: str | None, hint: str = "") -> Retriever:
        async def handler(metadata: IncidentMetadata, task: str) -> list[ContextItem]:
            records = await self._durable.search_knowledge(
                service=metadata.service,
                category=category,
                query=f"{task} {hint}".strip(),
                limit=HISTORY_LIMIT,
                exclude_incident_id=metadata.incident_id,
            )
            return [
                ContextItem(
                    kind="historical_incident",
                    ref_id=r.knowledge_id,
                    text=f"[{r.incident_id}] {r.summary}",
                    timestamp=r.created_at,
                    validated=r.validated,
                    suspicious=looks_like_injection(r.summary),
                )
                for r in records
            ]

        return handler

    def _rca(self, hint: str | None) -> Retriever:
        async def handler(metadata: IncidentMetadata, task: str) -> list[ContextItem]:
            reports = await self._durable.search_rca(
                service=metadata.service,
                query=f"{task} {hint or ''}".strip(),
                limit=HISTORY_LIMIT,
                exclude_incident_id=metadata.incident_id,
            )
            return [
                ContextItem(
                    kind="historical_rca",
                    ref_id=r.rca_id,
                    text=f"[{r.incident_id}] {r.root_cause}",
                    timestamp=r.created_at,
                    validated=True,
                    evidence_refs=tuple(r.supporting_evidence),
                    suspicious=looks_like_injection(r.root_cause),
                )
                for r in reports
            ]

        return handler

    async def _rejected(self, metadata: IncidentMetadata, task: str) -> list[ContextItem]:
        hypotheses = await self._durable.rejected_hypotheses(
            service=metadata.service, limit=HISTORY_LIMIT, exclude_incident_id=metadata.incident_id
        )
        return [
            ContextItem(
                kind="rejected_hypothesis",
                ref_id=f"rejected-{idx}",
                text=f"{h.hypothesis} - rejected because {h.reason}",
                validated=True,
                evidence_refs=tuple(h.evidence_refs),
            )
            for idx, h in enumerate(hypotheses)
        ]

    def _runbooks(self, hint: str | None) -> Retriever:
        async def handler(metadata: IncidentMetadata, task: str) -> list[ContextItem]:
            runbooks = await self._durable.search_runbooks(
                service=metadata.service,
                query=f"{task} {hint or ''}".strip(),
                limit=RUNBOOK_LIMIT,
            )
            return [
                ContextItem(
                    kind="runbook",
                    ref_id=rb.runbook_id,
                    text=f"{rb.title}: {rb.body[:_RUNBOOK_EXCERPT_CHARS]}",
                    validated=True,
                    suspicious=looks_like_injection(rb.body),
                )
                for rb in runbooks
            ]

        return handler

    async def _outcomes(self, metadata: IncidentMetadata, task: str) -> list[ContextItem]:
        records = await self._durable.remediation_history(
            service=metadata.service, action_type=None, limit=OUTCOME_LIMIT
        )
        return [
            ContextItem(
                kind="remediation_outcome",
                ref_id=r.remediation_id,
                text=(
                    f"[{r.incident_id}] {r.action_type} {r.parameters} -> {r.outcome} "
                    f"(execution {r.execution_status}); rollback: {r.rollback_details}"
                ),
                timestamp=r.created_at,
                validated=True,
            )
            for r in records
        ]
