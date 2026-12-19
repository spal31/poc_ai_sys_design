"""Experiment driver: the same cases, local or as a Langfuse dataset experiment."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from incident_eval.config import EvalSettings
from incident_eval.offline.dataset import EvalCase, case_from_item
from incident_eval.offline.gates import GateResult, all_passed, evaluate_gates, format_report
from incident_eval.offline.results import CaseResult
from incident_eval.offline.runner import CaseRunner


def default_run_name(prefix: str = "incident-poc") -> str:
    return f"{prefix}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"


async def run_local(runner: CaseRunner, cases: list[EvalCase], settings: EvalSettings,
                    *, run_name: str) -> tuple[list[CaseResult], list[GateResult], Path]:
    """Cases run one after another: each builds its own simulator platform and may call a paid model."""
    results = [await runner.run(case) for case in cases]
    gates = evaluate_gates(results, settings)
    report = settings.store_dir / "experiments" / f"{run_name}.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({
        "run_name": run_name, "passed": all_passed(gates),
        "gates": [g.__dict__ for g in gates], "cases": [r.model_dump(mode="json") for r in results],
    }, indent=2), encoding="utf-8")
    return results, gates, report


def run_langfuse(client: Any, runner: CaseRunner, settings: EvalSettings, *, run_name: str,  # noqa: ANN401
                 case_ids: set[str] | None = None) -> tuple[list[CaseResult], list[GateResult]]:
    """`dataset.run_experiment` over the seeded Langfuse dataset. Item scores and gate scores land on the run."""
    from langfuse import Evaluation

    dataset = client.get_dataset(settings.dataset_name)
    if case_ids is not None:
        dataset.items = [i for i in dataset.items if (i.metadata or {}).get("case_id") in case_ids]

    async def task(*, item: Any, **_: Any) -> dict[str, Any]:  # noqa: ANN401
        return (await runner.run(case_from_item(item))).model_dump(mode="json")

    def item_scores(*, output: dict[str, Any], **_: Any) -> list[Evaluation]:  # noqa: ANN401
        result = CaseResult.model_validate(output)
        return [Evaluation(name=name, value=float(view.value), comment=f"{view.verdict}: {view.comment}"[:500])
                for name, view in result.scores.items() if not isinstance(view.value, str)]

    gate_holder: list[GateResult] = []

    def gate_scores(*, item_results: list[Any], **_: Any) -> list[Evaluation]:  # noqa: ANN401
        results = [CaseResult.model_validate(r.output) for r in item_results]
        gates = evaluate_gates(results, settings)
        gate_holder[:] = gates
        return [Evaluation(name=f"gate:{g.name}", value=1.0 if g.passed else 0.0,
                           comment=f"observed={g.observed} required {g.threshold} {g.note}") for g in gates]

    experiment = dataset.run_experiment(name=run_name, run_name=run_name, task=task, evaluators=[item_scores],
                                        run_evaluators=[gate_scores], max_concurrency=1)
    client.flush()
    results = [CaseResult.model_validate(r.output) for r in experiment.item_results]
    return results, gate_holder or evaluate_gates(results, settings)


def print_report(results: list[CaseResult], gates: list[GateResult]) -> None:
    print(format_report(results, gates))  # noqa: T201 - CLI output


def run_sync(runner: CaseRunner, cases: list[EvalCase], settings: EvalSettings, *, run_name: str):  # noqa: ANN201
    return asyncio.run(run_local(runner, cases, settings, run_name=run_name))
