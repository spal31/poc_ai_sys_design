"""Redis key design (documented in CLAUDE.md). Every key carries a TTL."""

from typing import Final

SECTIONS: Final = frozenset(
    {"context", "baseline", "simulator_state", "remediation_status", "agent_status"}
)


def metadata_key(incident_id: str) -> str:
    return f"incident:{incident_id}:metadata"


def section_key(incident_id: str, section: str) -> str:
    return f"incident:{incident_id}:{section}"


def summary_key(incident_id: str) -> str:
    return f"incident:{incident_id}:summary"


def findings_key(incident_id: str) -> str:
    return f"incident:{incident_id}:findings"


def events_key(incident_id: str) -> str:
    return f"incident:{incident_id}:events"


def rca_key(incident_id: str) -> str:
    return f"incident:{incident_id}:rca"


def agent_summary_key(agent_id: str, incident_id: str) -> str:
    return f"agent:{agent_id}:session:{incident_id}"
