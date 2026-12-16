"""Tool output guardrail: type check, size limit, redaction and injection flagging."""

import json
from collections.abc import Iterator
from typing import Any

from pydantic import BaseModel, ValidationError

from contracts.evidence import UntrustedEvidence
from guardrails.errors import OutputRejected
from guardrails.injection import looks_like_injection
from guardrails.redaction import redact_value


class SanitizedOutput(BaseModel):
    data: dict[str, Any]
    evidence: list[UntrustedEvidence]
    injection_suspected: bool


def _strings(value: Any) -> Iterator[str]:  # noqa: ANN401 - walks arbitrary JSON-like data
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


class ToolOutputGuardrail:
    def __init__(self, *, max_chars: int) -> None:
        self._max_chars = max_chars

    def validate_and_sanitize(
        self, *, result: object, output_model: type[BaseModel], incident_id: str
    ) -> SanitizedOutput:
        if not isinstance(result, output_model):
            raise OutputRejected("unexpected_output_type", "Tool returned an unexpected result type.")
        raw = result.model_dump(mode="json")
        injection_suspected = any(looks_like_injection(text) for text in _strings(raw))
        data = redact_value(raw)
        evidence = self._extract_evidence(raw.get("evidence", []), incident_id)
        if len(json.dumps(data, default=str)) > self._max_chars:
            raise OutputRejected("output_too_large", "Tool result exceeds the size limit.")
        return SanitizedOutput(
            data=data, evidence=evidence, injection_suspected=injection_suspected
        )

    @staticmethod
    def _extract_evidence(items: list[dict[str, Any]], incident_id: str) -> list[UntrustedEvidence]:
        evidence: list[UntrustedEvidence] = []
        for item in items:
            try:
                parsed = UntrustedEvidence.model_validate(item)
            except ValidationError as err:
                raise OutputRejected("invalid_evidence", "Tool returned malformed evidence.") from err
            if parsed.incident_id != incident_id:
                raise OutputRejected("cross_incident_evidence", "Tool returned evidence for another incident.")
            evidence.append(
                parsed.model_copy(
                    update={
                        "content": redact_value(parsed.content),
                        "suspicious": looks_like_injection(parsed.content),
                    }
                )
            )
        return evidence
