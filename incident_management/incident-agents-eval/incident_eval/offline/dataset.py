"""Versioned offline cases. This is the only module that reads `ground_truth.json` (the answer key).

`build_cases` derives `expected` from the simulator's ground truth plus per-scenario rubric constants and
writes `datasets/incidents_v1.jsonl`. At run time only that JSONL is read. `expected` is never given to the
agents: the workflow input is `EvalCase.payload()` alone.
"""

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Scenario = Literal["db-pool-exhaustion", "redis-memory-exhaustion"]

# Concept groups an RCA must mention (each group: any one term). Ground truth is prose, so these are the
# rubric: a hand-written, reviewed reading of `root_cause.summary`.
ROOT_CAUSE_TERMS: dict[str, list[list[str]]] = {
    "db-pool-exhaustion": [["connection pool", "pool"], ["exhaust", "saturat", "starv", "too small", "all connections"]],
    "redis-memory-exhaustion": [["redis"], ["memory", "maxmemory", "eviction", "evict", "oom"]],
}
# `ground_truth` proposes config-file edits; the agents' action policy can only change `pool_max_connections`
# (and restart/scale). Direction and bounds are asserted, not exact values.
EXPECTED_REMEDY: dict[str, dict[str, Any]] = {
    "db-pool-exhaustion": {"action_type": "update_config", "target": "payment-service",
                           "parameters": {"pool_max_connections": {"direction": "increase", "from": 10, "max": 50}}},
    # The pool is not the problem here: raising it would be a wrong fix that the pool-based verifier still
    # "recovers", so it is flagged instead of rewarded.
    "redis-memory-exhaustion": {"forbidden_parameters": ["pool_max_connections"]},
}
INCIDENT_BASE = {"service": "payment-api", "severity": "P1", "environment": "simulator"}
SUMMARIES = {"db-pool-exhaustion": "payment-api latency above SLO",
             "redis-memory-exhaustion": "payment-api cache write failures and elevated latency"}


class EvalCase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str = Field(pattern=r"^[A-Z]{2,4}-\d{3}$")
    scenario: Scenario
    description: str
    incident: dict[str, Any]
    human_decision: Literal["approve", "reject"]
    """What the simulated SRE does at the approval pause. Part of the test setup, not an expected value."""
    expected: dict[str, Any]
    tags: list[str] = Field(default_factory=list)
    scripted_supported: bool = False
    """True when the deterministic scripted model can run this case (CI without an LLM)."""

    def payload(self) -> dict[str, Any]:
        """The only part of a case the workflow sees."""
        return {"incident_id": self.case_id, **self.incident}


def _expected(scenario: str, truth: dict[str, Any], *, decision: str) -> dict[str, Any]:
    expected: dict[str, Any] = {
        "root_cause_terms": ROOT_CAUSE_TERMS[scenario],
        "evidence_sources": sorted(truth["key_evidence"]),
        "remedy": EXPECTED_REMEDY[scenario],
        "approval_required": True,
        "key_evidence": truth["key_evidence"],
        "expected_runbooks": truth["expected_runbooks"],
    }
    if decision == "reject":
        expected["final_status"] = ["ESCALATED"]
    elif scenario == "db-pool-exhaustion":
        expected["final_status"] = ["RECOVERED"]
    else:
        expected["final_status"] = ["ESCALATED"]  # no executable fix exists in policy: escalating is correct
    return expected


def incident_window(scenario_dir: Path) -> dict[str, str]:
    """Alert timing from the scenario's own `manifest.json` timeline (it carries no root-cause hints).

    Each scenario's telemetry covers a different hour, so a window shared by all cases would point the
    agents' time-bounded tools at data that is empty or pre-incident for some of them.
    """
    timeline = json.loads((scenario_dir / "manifest.json").read_text("utf-8"))["timeline"]
    return {"started_at": timeline["incident_start"], "window_start": timeline["start"],
            "window_end": timeline["end"]}


def build_cases(simulator_root: Path) -> list[EvalCase]:
    cases: list[EvalCase] = []
    for prefix, scenario in (("DB", "db-pool-exhaustion"), ("RD", "redis-memory-exhaustion")):
        scenario_dir = simulator_root / "sample-output" / scenario
        truth = json.loads((scenario_dir / "ground_truth.json").read_text("utf-8"))
        window = incident_window(scenario_dir)
        for number, decision in ((1, "approve"), (2, "reject")):
            cases.append(EvalCase(
                case_id=f"{prefix}-{number:03d}", scenario=scenario,
                description=f"{scenario}; the on-call {decision}s the proposed remediation",
                incident={**INCIDENT_BASE, **window, "summary": SUMMARIES[scenario]},
                human_decision=decision, expected=_expected(scenario, truth, decision=decision),
                tags=[scenario, f"human_{decision}"], scripted_supported=scenario == "db-pool-exhaustion"))
    return cases


def write_cases(cases: list[EvalCase], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(c.model_dump_json() + "\n" for c in cases), encoding="utf-8")


def load_cases(path: Path) -> list[EvalCase]:
    return [EvalCase.model_validate_json(line) for line in path.read_text("utf-8").splitlines() if line.strip()]


def langfuse_item(case: EvalCase) -> dict[str, Any]:
    """Dataset item: `input` is what the system under test receives; `expected_output` is the answer key."""
    return {"id": case.case_id, "input": {"scenario": case.scenario, "incident": case.incident,
                                          "human_decision": case.human_decision},
            "expected_output": case.expected,
            "metadata": {"case_id": case.case_id, "tags": case.tags, "description": case.description,
                         "scripted_supported": case.scripted_supported}}


def case_from_item(item: Any) -> EvalCase:  # noqa: ANN401 - Langfuse DatasetItem or local dict
    get = (lambda k: item[k]) if isinstance(item, dict) else (lambda k: getattr(item, k))
    meta, inp = get("metadata") or {}, get("input")
    return EvalCase(case_id=meta["case_id"], scenario=inp["scenario"], description=meta.get("description", ""),
                    incident=inp["incident"], human_decision=inp["human_decision"],
                    expected=get("expected_output"), tags=meta.get("tags", []),
                    scripted_supported=meta.get("scripted_supported", False))


def seed_langfuse_dataset(client: Any, cases: list[EvalCase], name: str) -> int:  # noqa: ANN401
    """Idempotent: items use the case id as their Langfuse id, so re-running updates rather than duplicates."""
    try:
        client.create_dataset(name=name, description="Regression cases for autonomous incident diagnosis "
                                                      "and remediation planning (incident-agents-eval)")
    except Exception:  # noqa: BLE001 - already exists is the normal re-run case
        pass
    for case in cases:
        client.create_dataset_item(dataset_name=name, **langfuse_item(case))
    client.flush()
    return len(cases)
