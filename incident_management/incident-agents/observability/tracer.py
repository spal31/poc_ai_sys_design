"""Tracer abstraction with a Langfuse implementation.

Rules (design doc section 13):
- Tracing is optional. `NoopTracer` is the default; failures in a tracer are swallowed and
  logged, so observability can never change what an agent or the workflow does.
- Everything sent is redacted (`redact_value`) and size-capped. Langfuse's own `mask` hook
  applies the same redaction as a second layer.
- Free-form `input`/`output` content (prompts, model replies, agent output) is sent only when
  `capture_content` is on. Structural `metadata` (ids, statuses, counts, codes) is always sent.
- Langfuse credentials are read by the Langfuse SDK from `LANGFUSE_*` variables. This
  project never reads or logs them.
"""

import contextlib
import contextvars
import json
import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from guardrails.redaction import redact_value

logger = logging.getLogger(__name__)

SpanKind = Literal["span", "chain", "agent", "tool", "generation", "guardrail"]
MAX_CHARS = 4000


class SpanHandle(Protocol):
    trace_id: str | None
    """The Langfuse trace id when tracing is on, else None. Lets evaluation attach scores to the trace."""

    def update(
        self,
        *,
        output: Any = None,  # noqa: ANN401
        metadata: dict[str, Any] | None = None,
        level: Literal["DEFAULT", "WARNING", "ERROR"] | None = None,
        status_message: str | None = None,
        model: str | None = None,
        usage: dict[str, int] | None = None,
    ) -> None: ...

    def score(self, name: str, value: float | bool, comment: str | None = None) -> None:
        """Attach a score to the whole trace (for example `rca_validated`)."""
        ...

    def expect_exit_exception(self) -> None:
        """The exception about to propagate is control flow (an interrupt), not an error."""
        ...


class Tracer(Protocol):
    capture_content: bool

    def span(
        self,
        name: str,
        *,
        kind: SpanKind = "span",
        input: Any = None,  # noqa: ANN401, A002
        metadata: dict[str, Any] | None = None,
        session_id: str | None = None,
        tags: tuple[str, ...] = (),
        prompt: Any = None,  # noqa: ANN401
    ) -> "contextlib.AbstractContextManager[SpanHandle]": ...

    def flush(self) -> None: ...


# ----- No-op -----------------------------------------------------------------------------


class _NoopHandle:
    trace_id: str | None = None

    def update(self, **_: Any) -> None:  # noqa: ANN401
        return None

    def score(self, name: str, value: float | bool, comment: str | None = None) -> None:
        return None

    def expect_exit_exception(self) -> None:
        return None


_NOOP_HANDLE = _NoopHandle()


class NoopTracer:
    capture_content = False

    @contextmanager
    def span(self, name: str, **_: Any) -> Iterator[SpanHandle]:  # noqa: ANN401
        yield _NOOP_HANDLE

    def flush(self) -> None:
        return None


NOOP_TRACER = NoopTracer()


# ----- Sanitising ------------------------------------------------------------------------


def _default(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, (set, frozenset)):
        return sorted(map(str, value))
    return str(value)


def sanitize(value: Any) -> Any:  # noqa: ANN401
    """JSON-safe, redacted and size-capped copy of `value`."""
    if value is None:
        return None
    clean = redact_value(json.loads(json.dumps(value, default=_default)))
    text = json.dumps(clean, default=str)
    if len(text) > MAX_CHARS:
        return {"truncated": True, "chars": len(text), "preview": text[:MAX_CHARS]}
    return clean


def _content(value: Any, capture: bool) -> Any:  # noqa: ANN401
    if value is None:
        return None
    if capture:
        return sanitize(value)
    return {"content_captured": False, "chars": len(json.dumps(value, default=_default))}


# ----- Langfuse --------------------------------------------------------------------------


class _LangfuseHandle:
    def __init__(self, observation: Any, *, capture_content: bool) -> None:  # noqa: ANN401
        self._obs = observation
        self._capture = capture_content
        self.error_expected = False
        trace_id = getattr(observation, "trace_id", None)
        self.trace_id: str | None = trace_id if isinstance(trace_id, str) else None

    def update(
        self,
        *,
        output: Any = None,  # noqa: ANN401
        metadata: dict[str, Any] | None = None,
        level: str | None = None,
        status_message: str | None = None,
        model: str | None = None,
        usage: dict[str, int] | None = None,
    ) -> None:
        try:
            fields: dict[str, Any] = {}
            if output is not None:
                fields["output"] = _content(output, self._capture)
            if metadata:
                fields["metadata"] = sanitize(metadata)
            if level:
                fields["level"] = level
            if status_message:
                fields["status_message"] = sanitize(status_message)
            if model:
                fields["model"] = model
            if usage:
                fields["usage_details"] = usage
            self._obs.update(**fields)
        except Exception:  # noqa: BLE001 - tracing must never affect the caller
            logger.debug("tracing_update_failed", exc_info=True)

    def score(self, name: str, value: float | bool, comment: str | None = None) -> None:
        try:
            if isinstance(value, bool):
                self._obs.score_trace(name=name, value=float(value), data_type="BOOLEAN", comment=comment)
            else:
                self._obs.score_trace(name=name, value=float(value), data_type="NUMERIC", comment=comment)
        except Exception:  # noqa: BLE001
            logger.debug("tracing_score_failed", exc_info=True)

    def expect_exit_exception(self) -> None:
        self.error_expected = True


class LangfuseTracer:
    def __init__(self, client: Any, *, capture_content: bool = False) -> None:  # noqa: ANN401
        self._client = client
        self.capture_content = capture_content

    @contextmanager
    def span(
        self,
        name: str,
        *,
        kind: SpanKind = "span",
        input: Any = None,  # noqa: ANN401, A002
        metadata: dict[str, Any] | None = None,
        session_id: str | None = None,
        tags: tuple[str, ...] = (),
        prompt: Any = None,  # noqa: ANN401
    ) -> Iterator[SpanHandle]:
        stack = ExitStack()
        try:
            if session_id or tags:
                from langfuse import propagate_attributes

                stack.enter_context(
                    propagate_attributes(
                        session_id=session_id[:200] if session_id else None,
                        tags=list(tags) or None,
                        trace_name=name,
                    )
                )
            extra = {"prompt": prompt} if prompt is not None and kind == "generation" else {}
            observation = stack.enter_context(
                self._client.start_as_current_observation(
                    name=name,
                    as_type=kind,
                    input=_content(input, self.capture_content),
                    metadata=sanitize(metadata) if metadata else None,
                    **extra,
                )
            )
            handle = _LangfuseHandle(observation, capture_content=self.capture_content)
        except Exception:  # noqa: BLE001 - never let tracing break the traced code
            logger.warning("tracing_unavailable name=%s", name, exc_info=True)
            stack.close()
            yield _NOOP_HANDLE
            return
        try:
            yield handle
        except BaseException as exc:
            if not handle.error_expected:
                # Only the exception type: messages can carry payload values.
                handle.update(level="ERROR", status_message=type(exc).__name__)
            raise
        finally:
            try:
                stack.close()
            except Exception:  # noqa: BLE001
                logger.debug("tracing_close_failed", exc_info=True)

    def flush(self) -> None:
        try:
            self._client.flush()
        except Exception:  # noqa: BLE001
            logger.debug("tracing_flush_failed", exc_info=True)


def _mask(*, data: Any, **_: Any) -> Any:  # noqa: ANN401
    """Second redaction layer, applied by the Langfuse SDK to every payload."""
    return redact_value(data)


def build_langfuse_client(*, environment: str | None, tracing_enabled: bool) -> Any | None:  # noqa: ANN401
    """One Langfuse client shared by tracing and prompt management, or None if it cannot start.

    With `tracing_enabled=False` the client serves prompts only and exports no spans."""
    try:
        from langfuse import Langfuse

        return Langfuse(mask=_mask, environment=environment, tracing_enabled=tracing_enabled)
    except Exception:  # noqa: BLE001 - missing SDK or bad credentials must not stop the app
        logger.warning("langfuse_unavailable reason=client_init_failed", exc_info=True)
        return None


def build_tracer(
    *,
    enabled: bool,
    capture_content: bool = False,
    environment: str | None = None,
    client: Any = None,  # noqa: ANN401
) -> Tracer:
    """Return a Langfuse tracer, or the no-op tracer when disabled or unavailable."""
    if not enabled:
        return NOOP_TRACER
    client = client or build_langfuse_client(environment=environment, tracing_enabled=True)
    if client is None:
        return NOOP_TRACER
    return LangfuseTracer(client, capture_content=capture_content)


# ----- Recording (tests and local debugging) ---------------------------------------------


@dataclass
class RecordedSpan:
    name: str
    kind: str
    parent: str | None
    input: Any = None
    output: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)
    level: str | None = None
    status_message: str | None = None
    model: str | None = None
    usage: dict[str, int] | None = None
    scores: dict[str, float | bool] = field(default_factory=dict)
    session_id: str | None = None
    prompt: tuple[Any, Any] | None = None
    """(name, version) of the Langfuse prompt linked to a generation."""


_current: contextvars.ContextVar[str | None] = contextvars.ContextVar("recorded_span", default=None)


class _RecordingHandle:
    def __init__(self, record: RecordedSpan, capture: bool) -> None:
        self._r, self._capture = record, capture
        self.error_expected = False
        self.trace_id: str | None = None

    def update(self, *, output: Any = None, metadata: dict[str, Any] | None = None,  # noqa: ANN401
               level: str | None = None, status_message: str | None = None,
               model: str | None = None, usage: dict[str, int] | None = None) -> None:
        if output is not None:
            self._r.output = _content(output, self._capture)
        if metadata:
            self._r.metadata.update(sanitize(metadata))
        self._r.level = level or self._r.level
        self._r.status_message = status_message or self._r.status_message
        self._r.model = model or self._r.model
        self._r.usage = usage or self._r.usage

    def score(self, name: str, value: float | bool, comment: str | None = None) -> None:
        self._r.scores[name] = value

    def expect_exit_exception(self) -> None:
        self.error_expected = True


class RecordingTracer:
    """In-memory tracer applying the same sanitising rules as the Langfuse tracer."""

    def __init__(self, *, capture_content: bool = False) -> None:
        self.capture_content = capture_content
        self.spans: list[RecordedSpan] = []

    @contextmanager
    def span(self, name: str, *, kind: SpanKind = "span", input: Any = None,  # noqa: ANN401, A002
             metadata: dict[str, Any] | None = None, session_id: str | None = None,
             tags: tuple[str, ...] = (), prompt: Any = None) -> Iterator[SpanHandle]:  # noqa: ANN401
        record = RecordedSpan(
            name=name, kind=kind, parent=_current.get(),
            input=_content(input, self.capture_content),
            metadata=sanitize(metadata) or {}, session_id=session_id,
            prompt=(getattr(prompt, "name", None), getattr(prompt, "version", None)) if prompt else None,
        )
        self.spans.append(record)
        handle = _RecordingHandle(record, self.capture_content)
        token = _current.set(name)
        try:
            yield handle
        except BaseException as exc:
            if not handle.error_expected:
                record.level, record.status_message = "ERROR", type(exc).__name__
            raise
        finally:
            _current.reset(token)

    def flush(self) -> None:
        return None

    def named(self, prefix: str) -> list[RecordedSpan]:
        return [s for s in self.spans if s.name.startswith(prefix)]
