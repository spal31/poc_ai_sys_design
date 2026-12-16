"""Renders AgentContext for a prompt, keeping trusted instructions apart from evidence."""

import json

from context_engine.context_schemas import AgentContext
from guardrails.injection import neutralize_delimiters


def render_context_for_agent(context: AgentContext) -> str:
    """Trusted header first; all incident data inside one delimited, escaped data block."""
    trusted = "\n".join(f"- {rule}" for rule in context.restrictions)
    data = {
        "incident": context.incident_metadata,
        "service": context.service_metadata,
        "evidence": context.relevant_evidence,
        "history": context.historical_context,
        "runbooks": context.runbook_context,
        "previous_summary": context.previous_summary,
        "unavailable_sources": context.unavailable_sources,
        "truncated": context.truncated,
    }
    body = neutralize_delimiters(json.dumps(data, indent=2, sort_keys=True, default=str))
    return (
        f"Task: {neutralize_delimiters(context.current_task)}\n"
        f"Rules:\n{trusted}\n"
        "Sources listed in unavailable_sources could not be read; "
        "do not treat their absence as evidence that nothing is wrong.\n"
        f"<untrusted_data>\n{body}\n</untrusted_data>"
    )
