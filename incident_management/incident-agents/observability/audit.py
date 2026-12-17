"""Audit decorator that mirrors every tool-call audit event into the current trace.

The inner audit service runs first and stays authoritative: if it raises (a mutating call
that cannot be audited must fail closed) the error propagates and nothing is traced.
Only identifiers, outcomes and timings are sent; argument values and results never are.
"""

from observability.tracer import Tracer
from tool_platform.gateway.audit_service import AuditEvent, AuditService


class TracingAuditService:
    def __init__(self, inner: AuditService, tracer: Tracer) -> None:
        self._inner = inner
        self._tracer = tracer

    async def record(self, event: AuditEvent) -> None:
        await self._inner.record(event)
        level = "ERROR" if event.outcome == "error" else None
        if event.authorization == "denied":
            level = "WARNING"
        with self._tracer.span(
            f"tool:{event.tool_id}",
            kind="tool",
            metadata={
                "agent_id": event.agent_id,
                "incident_id": event.incident_id,
                "execution_id": event.execution_id,
                "correlation_id": event.correlation_id,
                "tool_version": event.tool_version,
                "authz_decision": event.authorization,
                "outcome": event.outcome,
                "error_code": event.error_code,
                "duration_ms": event.duration_ms,
                "result_chars": event.result_chars,
                "argument_names": list(event.argument_names),
                "injection_suspected": event.injection_suspected,
                "approval_present": event.approval_id is not None,
                "plan_hash": event.plan_hash,
            },
        ) as span:
            if level:
                span.update(level=level, status_message=event.error_code)  # type: ignore[arg-type]
