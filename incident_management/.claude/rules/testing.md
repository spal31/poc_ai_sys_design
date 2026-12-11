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
- incident-ingestion tests are pure: they use a fixed clock and need no network or containers.
- TODO: decide how Kafka, Redis, and LLM calls are faked or containerized once ingestion and agents exist.
