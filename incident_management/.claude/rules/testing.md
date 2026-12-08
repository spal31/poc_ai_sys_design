# Testing

- Framework: stdlib `unittest`. The tests are also pytest-compatible, but pytest is not installed.
- Component tests live next to the component, in `<component>/tests/test_*.py`. Run them from the component directory:
  - Full suite: `python -m unittest -v`
  - Single test: `python -m unittest tests.test_simulator.CliTest.test_custom_timeline`
- incident-simulator tests generate artifacts into temp dirs. They have no external dependencies.
- TODO: decide how Kafka, Redis, and LLM calls are faked or containerized once ingestion and agents exist.
