# Testing

- Framework per component:
  - incident-simulator: stdlib `unittest`. These tests are also pytest-compatible.
  - incident-ingestion: pytest, installed via `incident-ingestion/requirements-dev.txt`, with shared fixtures in `tests/conftest.py` and JSON payloads in `tests/fixtures/`.
- Component tests live next to the component, in `<component>/tests/test_*.py`. Run them from the component directory:
  - Simulator, full suite: `python -m unittest -v`
  - Simulator, single test: `python -m unittest tests.test_simulator.CliTest.test_custom_timeline`
  - Ingestion, full suite: `python -m pytest -v`
  - Ingestion, single test: `python -m pytest tests/test_prometheus_adapter.py::test_resolved_alert -v`
- incident-simulator tests generate artifacts into temp dirs. They have no external dependencies.
- incident-ingestion tests are pure: they use a fixed clock and need no network or containers. Kafka is faked with an in-memory `KafkaProducer` stand-in. The outbox worker runs against an in-memory `OutboxRepository` with injected `monotonic` and `rand`.
- Service and API tests use `tests/fakes.py::InMemoryIncidentRepository` and FastAPI's `TestClient` (needs `httpx`, in `requirements-dev.txt`). `tests/test_incident_repository.py` checks the incident repository with a fake DB-API connection. Its `test_pg_*` test is opt-in with the outbox ones below.
- Outbox SQL tests (`tests/test_outbox_repository.py`, `test_pg_*`) need real PostgreSQL and are skipped unless `OUTBOX_TEST_POSTGRES=1`: `docker compose up -d postgres`, then `OUTBOX_TEST_POSTGRES=1 python -m pytest tests/test_outbox_repository.py -v`. Each run uses a throwaway table.
- TODO: decide how Redis and LLM calls are faked or containerized once agents exist.
