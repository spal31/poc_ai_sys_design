import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
RECEIVED_AT = datetime(2026, 12, 8, 10, 7, 0, tzinfo=UTC)


def load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def fixed_clock() -> Callable[[], datetime]:
    return lambda: RECEIVED_AT


@pytest.fixture
def am_firing() -> dict[str, Any]:
    return load_fixture("alertmanager_firing.json")


@pytest.fixture
def am_resolved() -> dict[str, Any]:
    return load_fixture("alertmanager_resolved.json")


@pytest.fixture
def kibana_active() -> dict[str, Any]:
    return load_fixture("kibana_query_rule.json")


@pytest.fixture
def repo():
    from tests.fakes import InMemoryIncidentRepository

    return InMemoryIncidentRepository()


@pytest.fixture
def ingestion(repo, fixed_clock):
    from services import IngestionService

    return IngestionService(repo, clock=fixed_clock)
