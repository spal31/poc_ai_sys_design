"""Evidence references (not raw telemetry) from the evidence ledger."""

from context_engine.context_schemas import ContextItem
from guardrails.injection import looks_like_injection
from memory.protocols import EvidenceStore

MAX_EVIDENCE_ITEMS = 30


async def retrieve_evidence_references(store: EvidenceStore, incident_id: str) -> list[ContextItem]:
    evidence = await store.list(incident_id)
    return [
        ContextItem(
            kind="evidence",
            ref_id=e.evidence_id,
            text=f"[{e.source}] {e.content}",
            timestamp=e.timestamp,
            validated=False,
            evidence_refs=(e.evidence_id,),
            suspicious=e.suspicious or looks_like_injection(e.content),
        )
        for e in evidence[-MAX_EVIDENCE_ITEMS:]
    ]
