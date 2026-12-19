"""Run one simulated incident through the agent workflow with a real LLM.

Run from incident-agents/:  python scripts/run_incident.py [--scenario db-pool-exhaustion] [--yes|--no]

Needs AGENTS_LLM_MODEL (e.g. openai:gpt-4.1) and the provider's API key. For Langfuse traces also set
AGENTS_TRACING_ENABLED=true and LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / LANGFUSE_BASE_URL.
Values in a gitignored `.env` next to this folder's CLAUDE.md are loaded if not already set.
Telemetry comes from simulator sample-output (never ground_truth.json). The executor only simulates.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from platform_compat import ensure_uuid_utils  # noqa: E402

ensure_uuid_utils()

INCIDENT_ID = "INC-1001"
SIM_NOW = datetime(2026, 12, 8, 11, 5, tzinfo=UTC)  # just after the sample incident window
SCENARIOS = {"db-pool-exhaustion": "payment-service", "redis-memory-exhaustion": "payment-service"}


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), default="db-pool-exhaustion")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--yes", action="store_true", help="approve the remediation without asking")
    group.add_argument("--no", action="store_true", help="reject the remediation without asking")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    load_dotenv(ROOT.parent / ".env")

    from bootstrap import build_platform, seed_runbooks
    from config import PlatformSettings
    from guardrails import InMemoryApprovalService
    from llm.langchain_model import LangChainReasoningModel, build_chat_model
    from _evaluation import build_evaluation_sink
    from workflow import IncidentWorkflow, WorkflowDeps

    settings = PlatformSettings.from_env()
    if not settings.llm_model:
        print("Set AGENTS_LLM_MODEL, e.g. openai:gpt-4.1", file=sys.stderr)
        return 2

    start = time.monotonic()

    def clock() -> datetime:  # simulated "now" near the sample incident, advancing in real time
        return SIM_NOW + timedelta(seconds=time.monotonic() - start)

    simulator = settings.simulator_root
    approvals = InMemoryApprovalService(clock=clock, ttl=timedelta(minutes=30))
    platform = build_platform(
        settings,
        scenario_dirs={INCIDENT_ID: simulator / "sample-output" / args.scenario},
        clock=clock,
        deployments={"payment-service": []},
        initial_remediation_state={"payment-service": {"pool_max_connections": 10}},
        approvals=approvals,
    )
    await seed_runbooks(platform)
    model = LangChainReasoningModel(build_chat_model(settings.llm_model), platform.tracer)
    sink = build_evaluation_sink(platform, settings)
    workflow = IncidentWorkflow(WorkflowDeps(platform, model, approvals, clock, evaluation_sink=sink))

    payload = {
        "incident_id": INCIDENT_ID,
        "service": "payment-api",
        "severity": "P1",
        "environment": settings.environment,
        "started_at": "2026-12-08T10:30:00Z",
        "window_start": "2026-12-08T10:00:00Z",
        "window_end": "2026-12-08T11:00:00Z",
        "summary": "payment-api latency above SLO",
    }
    try:
        print(f"Running {INCIDENT_ID} ({args.scenario}) with {settings.llm_model} ...")
        state = await workflow.run(payload)
        if state.get("__interrupt__"):
            shown = state["__interrupt__"][0].value
            print("\n=== Approval requested ===")
            print(json.dumps(shown, indent=2, default=str))
            if args.yes:
                approved = True
            elif args.no:
                approved = False
            else:
                approved = input("Approve this remediation? [y/N] ").strip().lower() == "y"
            state = await workflow.resume(
                INCIDENT_ID, approved=approved, approved_by="oncall-demo", plan_hash=state["plan_hash"]
            )
        print("\n=== Final state ===")
        for key in ("incident_status", "rca_status", "plan_hash", "errors"):
            if key in state:
                print(f"{key}: {state[key]}")
        print(json.dumps({k: v for k, v in state.items() if k.startswith(("rca", "remed", "verif"))},
                         indent=2, default=str)[:6000])
        return 0
    finally:
        platform.tracer.flush()  # short-lived process: send pending spans to Langfuse
        await platform.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
