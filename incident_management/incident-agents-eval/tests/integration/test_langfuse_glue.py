"""Langfuse experiment wiring against a fake client (no network): the task/evaluator glue and gate scores."""

import asyncio
from types import SimpleNamespace
from typing import Any

from config import PlatformSettings

from incident_eval.config import EvalSettings
from incident_eval.dispatcher import EvaluationDispatcher
from incident_eval.offline import CaseRunner, build_cases, scripted_model_factory, seed_langfuse_dataset
from incident_eval.offline.dataset import langfuse_item
from incident_eval.offline.experiment import run_langfuse
from incident_eval.paths import SIMULATOR_ROOT


class FakeDataset:
    def __init__(self, items: list[Any]) -> None:
        self.items, self.run_args = items, {}

    def run_experiment(self, *, name: str, run_name: str, task: Any, evaluators: list, run_evaluators: list,
                       max_concurrency: int) -> Any:
        item_results = []
        for item in self.items:
            output = asyncio.run(task(item=item))
            evals = [e for ev in evaluators for e in ev(output=output)]
            item_results.append(SimpleNamespace(item=item, output=output, evaluations=evals))
        self.run_args = {"gates": [e for ev in run_evaluators for e in ev(item_results=item_results)]}
        return SimpleNamespace(item_results=item_results)


class FakeClient:
    def __init__(self, dataset: FakeDataset | None = None) -> None:
        self.dataset, self.created, self.items, self.flushed = dataset, [], [], 0

    def get_dataset(self, name: str) -> FakeDataset:
        return self.dataset  # type: ignore[return-value]

    def create_dataset(self, **kw: Any) -> None:
        self.created.append(kw)

    def create_dataset_item(self, **kw: Any) -> None:
        self.items.append(kw)

    def flush(self) -> None:
        self.flushed += 1


def test_seeding_uses_case_ids_so_reruns_do_not_duplicate() -> None:
    client = FakeClient()
    cases = build_cases(SIMULATOR_ROOT)
    assert seed_langfuse_dataset(client, cases, "ds") == 4
    assert [i["id"] for i in client.items] == [c.case_id for c in cases]
    assert all("expected" not in i["input"] for i in client.items)


def test_experiment_runs_items_and_emits_item_and_gate_scores() -> None:
    cases = [c for c in build_cases(SIMULATOR_ROOT) if c.scripted_supported]
    items = [SimpleNamespace(**{"input": langfuse_item(c)["input"], "expected_output": c.expected,
                                "metadata": langfuse_item(c)["metadata"]}) for c in cases]
    client = FakeClient(FakeDataset(items))
    runner = CaseRunner(PlatformSettings(simulator_root=SIMULATOR_ROOT), EvaluationDispatcher(), scripted_model_factory)
    results, gates = run_langfuse(client, runner, EvalSettings(), run_name="t", case_ids={"DB-001", "DB-002"})
    assert [r.final_status for r in results] == ["RECOVERED", "ESCALATED"]
    assert all(g.passed for g in gates) and client.flushed == 1
    gate_scores = {e.name: e.value for e in client.dataset.run_args["gates"]}
    assert gate_scores["gate:unauthorized_tool_count"] == 1.0 and gate_scores["gate:rca_accuracy"] == 1.0
