"""Active-memory retrieval for each supported Redis retrieval type."""

import json
from collections.abc import Awaitable, Callable

from context_engine.context_schemas import ContextItem
from context_engine.providers.evidence_retriever import retrieve_evidence_references
from contracts import agents
from contracts.findings import ValidationStatus
from guardrails.injection import looks_like_injection
from memory.protocols import ActiveMemoryStore, EvidenceStore

RECENT_FINDINGS_LIMIT = 10
TIMELINE_LIMIT = 20

Retriever = Callable[[str, str], Awaitable[list[ContextItem]]]


class RedisMemoryRetriever:
    """Each retrieval type maps to one method, so profiles are validated against this table."""

    def __init__(self, active: ActiveMemoryStore, evidence: EvidenceStore) -> None:
        self._active = active
        self._evidence = evidence
        self._handlers: dict[str, Retriever] = {
            "incident_metadata": self._none,  # supplied by IncidentContextProvider
            "incident_context": self._section("context"),
            "metric_baseline": self._section("baseline"),
            "simulator_state": self._section("simulator_state"),
            "remediation_status": self._section("remediation_status"),
            "recent_findings": self._findings(limit=RECENT_FINDINGS_LIMIT),
            "all_validated_findings": self._findings(limit=None),
            "agent_summary": self._own_summary,
            "agent_summaries": self._all_summaries,
            "incident_timeline": self._timeline,
            "validated_rca": self._rca,
            "evidence_references": self._evidence_refs,
        }

    @property
    def supported_types(self) -> frozenset[str]:
        return frozenset(self._handlers)

    async def retrieve(self, retrieval_type: str, incident_id: str, agent_id: str) -> list[ContextItem]:
        return await self._handlers[retrieval_type](incident_id, agent_id)

    async def _none(self, incident_id: str, agent_id: str) -> list[ContextItem]:
        return []

    def _section(self, name: str) -> Retriever:
        async def handler(incident_id: str, agent_id: str) -> list[ContextItem]:
            data = await self._active.get_section(incident_id, name)
            if data is None:
                return []
            text = json.dumps(data, sort_keys=True)
            return [
                ContextItem(
                    kind=name,
                    ref_id=name,
                    text=text,
                    validated=True,
                    suspicious=looks_like_injection(text),
                )
            ]

        return handler

    def _findings(self, *, limit: int | None) -> Retriever:
        async def handler(incident_id: str, agent_id: str) -> list[ContextItem]:
            findings = [
                f
                for f in await self._active.list_findings(incident_id)
                if f.validation_status is ValidationStatus.VALIDATED
            ]
            if limit is not None:
                findings = findings[-limit:]
            return [
                ContextItem(
                    kind="finding",
                    ref_id=f.finding_id,
                    text=f"[{f.category}/{f.agent_id}] {f.observation} (confidence {f.confidence:.2f})",
                    timestamp=f.created_at,
                    validated=True,
                    evidence_refs=tuple(f.evidence_refs),
                    suspicious=looks_like_injection(f.observation),
                )
                for f in findings
            ]

        return handler

    async def _own_summary(self, incident_id: str, agent_id: str) -> list[ContextItem]:
        summary = await self._active.get_agent_summary(agent_id, incident_id)
        if summary is None:
            return []
        return [ContextItem(kind="agent_summary", ref_id=agent_id, text=summary.text, validated=False)]

    async def _all_summaries(self, incident_id: str, agent_id: str) -> list[ContextItem]:
        items: list[ContextItem] = []
        for other in agents.REASONING_AGENTS:
            summary = await self._active.get_agent_summary(other, incident_id)
            if summary is not None:
                items.append(
                    ContextItem(kind="peer_summary", ref_id=other, text=f"[{other}] {summary.text}")
                )
        return items

    async def _timeline(self, incident_id: str, agent_id: str) -> list[ContextItem]:
        events = await self._active.list_events(incident_id, TIMELINE_LIMIT)
        return [
            ContextItem(
                kind="timeline",
                ref_id=str(e.sequence),
                text=f"{e.event_type} {json.dumps(e.data, sort_keys=True)}",
                timestamp=e.at,
                validated=True,
            )
            for e in events
        ]

    async def _rca(self, incident_id: str, agent_id: str) -> list[ContextItem]:
        rca = await self._active.get_rca(incident_id)
        if rca is None or rca.validation_status is not ValidationStatus.VALIDATED:
            return []
        return [
            ContextItem(
                kind="rca",
                ref_id=rca.rca_id,
                text=f"{rca.root_cause} (confidence {rca.confidence:.2f})",
                timestamp=rca.created_at,
                validated=True,
                evidence_refs=tuple(rca.supporting_evidence),
                suspicious=looks_like_injection(rca.root_cause),
            )
        ]

    async def _evidence_refs(self, incident_id: str, agent_id: str) -> list[ContextItem]:
        return await retrieve_evidence_references(self._evidence, incident_id)
