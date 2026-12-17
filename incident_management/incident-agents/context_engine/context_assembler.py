"""Builds the final typed AgentContext from selected items."""

from collections.abc import Sequence
from typing import Any

from context_engine.context_schemas import AgentContext, ContextItem, ContextProfile
from contracts.incident import IncidentMetadata
from guardrails.redaction import redact_value

_HISTORICAL_KINDS = frozenset(
    {"historical_incident", "historical_rca", "rejected_hypothesis", "remediation_outcome"}
)


def _view(item: ContextItem) -> dict[str, Any]:
    return {
        "kind": item.kind,
        "ref_id": item.ref_id,
        "text": item.text,
        "timestamp": None if item.timestamp is None else item.timestamp.isoformat(),
        "validated": item.validated,
        "evidence_refs": list(item.evidence_refs),
        "suspicious": item.suspicious,
    }


class ContextAssembler:
    def assemble(
        self,
        *,
        profile: ContextProfile,
        metadata: IncidentMetadata,
        task: str,
        incident_metadata: dict[str, Any],
        service_metadata: dict[str, Any],
        items: Sequence[ContextItem],
        unavailable: Sequence[str],
        truncated: bool,
        tokens: int,
    ) -> AgentContext:
        evidence: list[dict[str, Any]] = []
        history: list[dict[str, Any]] = []
        runbooks: list[dict[str, Any]] = []
        previous_summary: str | None = None
        for item in items:
            if item.kind == "agent_summary":
                previous_summary = item.text
            elif item.kind == "runbook":
                runbooks.append(_view(item))
            elif item.kind in _HISTORICAL_KINDS:
                history.append(_view(item))
            else:
                evidence.append(_view(item))
        # Secrets are redacted before anything reaches a prompt.
        return AgentContext(
            incident_id=metadata.incident_id,
            agent_id=profile.agent_id,
            current_task=task,
            incident_metadata=redact_value(incident_metadata),
            service_metadata=redact_value(service_metadata),
            relevant_evidence=redact_value(evidence),
            historical_context=redact_value(history),
            runbook_context=redact_value(runbooks),
            previous_summary=None if previous_summary is None else redact_value(previous_summary),
            restrictions=list(profile.restrictions),
            unavailable_sources=sorted(unavailable),
            truncated=truncated,
            estimated_tokens=tokens,
            profile_version=profile.version,
        )
