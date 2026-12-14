import pytest

from repositories.incident_repository import IncidentQuery
from services import IncidentNotFoundError, IncidentService, PersistenceError


def test_get_returns_stored_incident(ingestion, repo, am_firing):
    [item] = ingestion.ingest("prometheus", am_firing).incidents
    assert IncidentService(repo).get(item.incident_id).incident_id == item.incident_id


def test_get_unknown_raises_not_found(repo):
    with pytest.raises(IncidentNotFoundError):
        IncidentService(repo).get("missing")


def test_search_page_echoes_limit_and_offset(ingestion, repo, am_firing):
    ingestion.ingest("prometheus", am_firing)
    page = IncidentService(repo).search(IncidentQuery(limit=5, offset=1))
    assert (page.total, page.items, page.limit, page.offset) == (1, (), 5, 1)


@pytest.mark.parametrize("call", [lambda s: s.get("x"), lambda s: s.search(IncidentQuery())])
def test_storage_errors_are_wrapped_without_details(repo, call):
    repo.fail_with = RuntimeError("password=hunter2")
    with pytest.raises(PersistenceError) as e:
        call(IncidentService(repo))
    assert "hunter2" not in str(e.value) and e.value.__cause__ is None
