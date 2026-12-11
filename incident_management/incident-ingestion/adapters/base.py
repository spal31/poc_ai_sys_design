"""Abstract adapter interface: raw source payload -> list[CanonicalIncident].

``adapt`` is a template method: ``parse`` validates the payload into the adapter's raw Pydantic model,
then ``normalize`` maps it to canonical incidents. Only ``AdapterError`` subclasses escape ``adapt``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar, Generic, TypeVar

from pydantic import BaseModel, ValidationError

from schemas.canonical import AlertSource, CanonicalIncident

RawT = TypeVar("RawT", bound=BaseModel)
Payload = Mapping[str, Any] | bytes | str
Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


class AdapterError(Exception):
    """Base class for every error an adapter may raise."""


class UnknownSourceError(AdapterError):
    def __init__(self, source: object) -> None:
        super().__init__(f"no adapter registered for source {source!r}")


# Error locations below these fields are payload-supplied dict keys, so they are redacted (RULES §4.2).
_FREE_FORM_KEYS = frozenset(
    {"labels", "annotations", "groupLabels", "commonLabels", "commonAnnotations", "group_labels",
     "common_labels", "common_annotations"}
)


def _redact_loc(loc: tuple[int | str, ...]) -> tuple[int | str, ...]:
    out: list[int | str] = []
    for i, part in enumerate(loc):
        out.append("<key>" if i > 0 and loc[i - 1] in _FREE_FORM_KEYS else part)
    return tuple(out)


class PayloadValidationError(AdapterError):
    """The payload could not be parsed or normalized. Never carries payload contents."""

    def __init__(self, source: AlertSource, errors: list[dict[str, Any]]) -> None:
        self.source = source
        self.errors = errors
        details = "; ".join(f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in errors)
        super().__init__(f"invalid {source.value} payload ({len(errors)} error(s)): {details}")

    @classmethod
    def from_validation_error(cls, source: AlertSource, exc: ValidationError) -> PayloadValidationError:
        # Strip input values and context so payload contents can't leak into logs or error responses.
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        return cls(source, [{**e, "loc": _redact_loc(e["loc"])} for e in errors])


class AlertAdapter(ABC, Generic[RawT]):
    source: ClassVar[AlertSource]
    raw_model: ClassVar[type[BaseModel]]

    def __init__(self, clock: Clock = utc_now) -> None:
        self._clock = clock

    def parse(self, payload: Payload) -> RawT:
        """Validate ``payload`` (a decoded JSON object, or JSON text/bytes) into the raw model."""
        try:
            if isinstance(payload, (str, bytes, bytearray)):
                return self.raw_model.model_validate_json(payload)  # type: ignore[return-value]
            return self.raw_model.model_validate(payload)  # type: ignore[return-value]
        except ValidationError as exc:
            raise PayloadValidationError.from_validation_error(self.source, exc) from None

    @abstractmethod
    def normalize(self, raw: RawT) -> list[CanonicalIncident]:
        """Map a validated raw payload to canonical incidents. Must be pure apart from ``self.now()``."""

    def adapt(self, payload: Payload) -> list[CanonicalIncident]:
        raw = self.parse(payload)
        try:
            return self.normalize(raw)
        except ValidationError as exc:
            raise PayloadValidationError.from_validation_error(self.source, exc) from None

    def now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise AdapterError("adapter clock returned a naive datetime")
        return value.astimezone(UTC)
