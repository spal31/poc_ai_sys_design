"""Create/update the Langfuse dataset from datasets/incidents_v1.jsonl (idempotent: item id = case id).

Run from incident-agents-eval/:  python scripts/seed_langfuse_dataset.py
Needs LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY and LANGFUSE_BASE_URL (or LANGFUSE_HOST).
"""

import sys

from _common import load_env

load_env()

from incident_eval.config import EvalSettings  # noqa: E402
from incident_eval.offline import load_cases, seed_langfuse_dataset  # noqa: E402

if __name__ == "__main__":
    from langfuse import Langfuse

    settings = EvalSettings.from_env()
    cases = load_cases(settings.dataset_path)
    try:
        count = seed_langfuse_dataset(Langfuse(), cases, settings.dataset_name)
    except Exception as err:  # noqa: BLE001 - CLI boundary: type only, never the message
        print(f"seeding failed: {type(err).__name__}", file=sys.stderr)
        raise SystemExit(2) from None
    print(f"seeded {count} items into Langfuse dataset {settings.dataset_name!r}")
