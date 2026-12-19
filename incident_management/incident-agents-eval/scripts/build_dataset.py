"""Regenerate datasets/incidents_v1.jsonl from the simulator's ground truth (eval is the only reader).

Run from incident-agents-eval/:  python scripts/build_dataset.py
"""

from _common import EVAL_ROOT

from incident_eval.config import EvalSettings
from incident_eval.offline import build_cases, write_cases
from incident_eval.paths import SIMULATOR_ROOT

if __name__ == "__main__":
    settings = EvalSettings.from_env()
    cases = build_cases(SIMULATOR_ROOT)
    write_cases(cases, settings.dataset_path)
    print(f"wrote {len(cases)} cases to {settings.dataset_path.relative_to(EVAL_ROOT)}")
