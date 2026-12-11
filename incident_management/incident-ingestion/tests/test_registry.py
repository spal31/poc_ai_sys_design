from datetime import datetime

import pytest

from adapters import (
    ADAPTERS,
    AdapterError,
    ElasticsearchAdapter,
    PrometheusAdapter,
    UnknownSourceError,
    get_adapter,
)
from schemas import AlertSource
from tests.conftest import RECEIVED_AT


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (AlertSource.PROMETHEUS, PrometheusAdapter),
        ("prometheus", PrometheusAdapter),
        (AlertSource.ELASTICSEARCH, ElasticsearchAdapter),
        ("elasticsearch", ElasticsearchAdapter),
    ],
)
def test_get_adapter(source, expected):
    assert isinstance(get_adapter(source), expected)


@pytest.mark.parametrize("source", ["datadog", "", "Prometheus", None, 1])
def test_unknown_source(source):
    with pytest.raises(UnknownSourceError):
        get_adapter(source)


def test_unknown_source_is_adapter_error():
    assert issubclass(UnknownSourceError, AdapterError)


def test_every_source_has_an_adapter():
    assert set(ADAPTERS) == set(AlertSource)


def test_registry_keys_match_adapter_source():
    for source, adapter_cls in ADAPTERS.items():
        assert adapter_cls.source is source


def test_clock_is_passed_through(am_firing):
    [incident] = get_adapter("prometheus", clock=lambda: RECEIVED_AT).adapt(am_firing)
    assert incident.received_at == RECEIVED_AT


def test_naive_clock_rejected(am_firing):
    adapter = get_adapter("prometheus", clock=lambda: datetime(2026, 1, 1))
    with pytest.raises(AdapterError, match="naive"):
        adapter.adapt(am_firing)
