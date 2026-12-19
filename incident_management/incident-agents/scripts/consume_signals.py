"""Consume ingested incidents from Kafka (`incident.signals`) and run each through the agent workflow.

Run from incident-agents/:  python scripts/consume_signals.py

Needs Kafka up with incident-ingestion's outbox relay publishing, AGENTS_LLM_MODEL (e.g. openai:gpt-4.1) and the
provider's API key. Optional: AGENTS_KAFKA_BOOTSTRAP_SERVERS, AGENTS_SIGNALS_TOPIC, AGENTS_CONSUMER_GROUP, and the
Langfuse variables described in run_incident.py. Values in a gitignored `.env` are loaded if not already set.

Telemetry is the simulator's sample-output for the scenario matching the alert name (never ground_truth.json), so
the platform clock is simulated just after the sample window, as in run_incident.py. The executor only simulates.
A run that needs approval stays pending: this process never approves. Stop with Ctrl+C.
"""

import asyncio
import logging
import os
import signal
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from platform_compat import ensure_uuid_utils  # noqa: E402

ensure_uuid_utils()

SIM_NOW = datetime(2026, 12, 8, 11, 5, tzinfo=UTC)


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_dotenv(ROOT / ".env")
    load_dotenv(ROOT.parent / ".env")

    from bootstrap import build_platform, seed_runbooks
    from config import PlatformSettings
    from guardrails import InMemoryApprovalService
    from intake.kafka_source import build_consumer, consume
    from intake.processor import SignalProcessor
    from intake.signals import SignalMapper
    from llm.langchain_model import LangChainReasoningModel, build_chat_model
    from _evaluation import build_evaluation_sink
    from workflow import IncidentWorkflow, WorkflowDeps

    settings = PlatformSettings.from_env()
    if not settings.llm_model:
        print("Set AGENTS_LLM_MODEL, e.g. openai:gpt-4.1", file=sys.stderr)
        return 2

    start = time.monotonic()

    def clock() -> datetime:
        return SIM_NOW + timedelta(seconds=time.monotonic() - start)

    approvals = InMemoryApprovalService(clock=clock, ttl=timedelta(minutes=30))
    platform = build_platform(
        settings,
        scenario_dirs={},  # each incident is registered when its signal arrives
        clock=clock,
        deployments={"payment-service": []},
        initial_remediation_state={"payment-service": {"pool_max_connections": 10}},
        approvals=approvals,
    )
    await seed_runbooks(platform)
    model = LangChainReasoningModel(build_chat_model(settings.llm_model), platform.tracer)
    sink = build_evaluation_sink(platform, settings)
    workflow = IncidentWorkflow(WorkflowDeps(platform, model, approvals, clock, evaluation_sink=sink))
    mapper = SignalMapper(
        platform.inventory, simulator_root=settings.simulator_root, environment=settings.environment
    )
    processor = SignalProcessor(mapper, platform.telemetry, workflow)

    stopping = False

    def stop(*_: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    print(f"Consuming {settings.signals_topic} from {settings.kafka_bootstrap_servers} as {settings.consumer_group}")
    try:
        await consume(build_consumer(settings), processor, should_stop=lambda: stopping)
        return 0
    finally:
        platform.tracer.flush()
        await platform.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
