"""Composition helper for the scripts: attaches the evaluation sink when `AGENTS_EVALUATION_ENABLED=true`.

The evaluation layer lives in the sibling `incident-agents-eval/` project. Only scripts (composition roots)
import it, so the workflow and platform never depend on evaluation code."""

import sys
from pathlib import Path
from typing import Any

EVAL_ROOT = Path(__file__).resolve().parents[2] / "incident-agents-eval"


def build_evaluation_sink(platform: Any, settings: Any) -> Any:  # noqa: ANN401
    if not settings.evaluation_enabled:
        return None
    sys.path.insert(0, str(EVAL_ROOT))
    from incident_eval.runtime.wiring import build_runtime_sink

    sink = build_runtime_sink(platform)
    print("Evaluation sink on: stage snapshots and events go to the eval store (see incident-agents-eval/README.md)")
    return sink
