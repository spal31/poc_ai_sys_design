import pytest

from core.config import IngestionSettings
from services import EnrichmentService, ServiceContext


def _enrich(incident, catalog=None, default_env="production"):
    return EnrichmentService(IngestionSettings(default_environment=default_env), catalog).enrich(incident)


@pytest.fixture
def incident(ingestion, am_firing, repo):
    [item] = ingestion.ingest("prometheus", am_firing).incidents
    return repo.incidents[item.incident_id]


def test_default_environment_applied_when_labels_have_none(incident):
    bare = incident.model_copy(update={"labels": {}, "environment": None})
    assert _enrich(bare, default_env="Staging").environment == "staging"


def test_label_environment_beats_default(incident):
    labelled = incident.model_copy(update={"labels": {"env": "prod"}})
    assert _enrich(labelled, default_env="staging").environment == "production"


def test_catalog_fills_missing_team_and_runbook_but_not_existing(incident):
    bare = incident.model_copy(update={"team": None, "runbook_url": None})
    out = _enrich(bare, {"Payment-Service": ServiceContext(team="t", runbook_url="rb")})
    assert (out.team, out.runbook_url) == ("t", "rb")
    kept = incident.model_copy(update={"team": "mine", "runbook_url": "mine-rb"})
    out = _enrich(kept, {"payment-service": ServiceContext(team="t", runbook_url="rb")})
    assert (out.team, out.runbook_url) == ("mine", "mine-rb")


def test_unknown_service_leaves_gaps_empty(incident):
    bare = incident.model_copy(update={"team": None, "runbook_url": None})
    out = _enrich(bare, {"other": ServiceContext(team="t")})
    assert out.team is None and out.runbook_url is None


def test_enrich_does_not_mutate_input(incident):
    before = incident.model_dump()
    _enrich(incident, {"payment-service": ServiceContext(team="t")})
    assert incident.model_dump() == before
