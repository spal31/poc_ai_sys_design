"""Adapter registry. Callers use ``get_adapter(source).adapt(payload)``."""

from __future__ import annotations

from adapters.base import (
    AdapterError,
    AlertAdapter,
    Clock,
    PayloadValidationError,
    UnknownSourceError,
    utc_now,
)
from adapters.elasticsearch import ElasticsearchAdapter
from adapters.prometheus import PrometheusAdapter
from schemas.canonical import AlertSource

ADAPTERS: dict[AlertSource, type[AlertAdapter]] = {
    PrometheusAdapter.source: PrometheusAdapter,
    ElasticsearchAdapter.source: ElasticsearchAdapter,
}


def get_adapter(source: AlertSource | str, clock: Clock = utc_now) -> AlertAdapter:
    try:
        key = AlertSource(source)
    except ValueError:
        raise UnknownSourceError(source) from None
    adapter_cls = ADAPTERS.get(key)
    if adapter_cls is None:
        raise UnknownSourceError(source)
    return adapter_cls(clock=clock)


__all__ = [
    "ADAPTERS",
    "AdapterError",
    "AlertAdapter",
    "ElasticsearchAdapter",
    "PayloadValidationError",
    "PrometheusAdapter",
    "UnknownSourceError",
    "get_adapter",
]
