"""Tracing layer (Langfuse). Optional, off by default, and never able to affect control flow."""

from observability.audit import TracingAuditService
from observability.tracer import (
    NOOP_TRACER,
    LangfuseTracer,
    NoopTracer,
    RecordingTracer,
    SpanHandle,
    Tracer,
    build_langfuse_client,
    build_tracer,
)

__all__ = [
    "NOOP_TRACER",
    "LangfuseTracer",
    "NoopTracer",
    "RecordingTracer",
    "SpanHandle",
    "Tracer",
    "TracingAuditService",
    "build_langfuse_client",
    "build_tracer",
]
