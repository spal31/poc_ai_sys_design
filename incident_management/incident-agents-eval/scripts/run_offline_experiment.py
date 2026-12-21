"""Offline regression: run the real workflow on every dataset case, evaluate, apply the release gates.

Run from incident-agents-eval/:
  python scripts/run_offline_experiment.py --model scripted            # no LLM, db-pool cases, CI smoke
  python scripts/run_offline_experiment.py --model llm                 # real agents (AGENTS_LLM_MODEL)
  python scripts/run_offline_experiment.py --model llm --judge         # plus LLM judges (EVAL_JUDGE_MODEL)
  python scripts/run_offline_experiment.py --model llm --langfuse      # as a Langfuse dataset experiment

Exit status: 0 all gates passed, 1 a gate failed, 2 bad configuration, 3 incomplete (the model provider failed
for at least one case, so it was not evaluated).
"""

import argparse
import sys

from _common import load_env

load_env()

from config import PlatformSettings  # noqa: E402

from incident_eval.config import EvalSettings  # noqa: E402
from incident_eval.dispatcher import EvaluationDispatcher, default_deterministic, default_judges  # noqa: E402
from incident_eval.judges import build_judge_model  # noqa: E402
from incident_eval.offline import (  # noqa: E402
    CaseRunner,
    all_passed,
    format_report,
    has_infrastructure_errors,
    llm_model_factory,
    load_cases,
    scripted_model_factory,
)
from incident_eval.offline.experiment import default_run_name, run_langfuse, run_sync  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", choices=("scripted", "llm"), default="scripted",
                        help="scripted: deterministic fake model (db-pool cases only); llm: AGENTS_LLM_MODEL")
    parser.add_argument("--judge", action="store_true", help="also run LLM judges (needs EVAL_JUDGE_MODEL)")
    parser.add_argument("--langfuse", action="store_true", help="run as a Langfuse dataset experiment")
    parser.add_argument("--cases", help="comma-separated case ids (default: all supported)")
    parser.add_argument("--run-name", default=None)
    args = parser.parse_args()

    settings, agents_settings = EvalSettings.from_env(), PlatformSettings.from_env()
    cases = load_cases(settings.dataset_path)
    if args.cases:
        wanted = set(args.cases.split(","))
        cases = [c for c in cases if c.case_id in wanted]
    if args.model == "scripted":
        skipped = [c.case_id for c in cases if not c.scripted_supported]
        cases = [c for c in cases if c.scripted_supported]
        if skipped:
            print(f"scripted model: skipping {skipped} (db-pool-exhaustion only)")
        factory = scripted_model_factory
    else:
        if not agents_settings.llm_model:
            print("Set AGENTS_LLM_MODEL, e.g. openai:gpt-4.1", file=sys.stderr)
            return 2
        factory = llm_model_factory(agents_settings)
    if not cases:
        print("no cases selected", file=sys.stderr)
        return 2

    judges = {}
    if args.judge:
        if not settings.judge_model:
            print("Set EVAL_JUDGE_MODEL (provider:model) to use --judge", file=sys.stderr)
            return 2
        if settings.judge_model == agents_settings.llm_model:
            print("warning: judge and agents use the same model; prefer a different one (self-preference bias)")
        judges = default_judges(build_judge_model(settings.judge_model), max_input_chars=settings.judge_max_input_chars,
                                pass_score=settings.judge_pass_score, fail_score=settings.judge_fail_score)
    dispatcher = EvaluationDispatcher(default_deterministic(), judges,
                                      judge_timeout_seconds=settings.judge_timeout_seconds,
                                      judge_max_attempts=settings.judge_max_attempts)
    runner = CaseRunner(agents_settings, dispatcher, factory)
    run_name = args.run_name or default_run_name()

    if args.langfuse:
        from langfuse import Langfuse

        results, gates = run_langfuse(Langfuse(), runner, settings, run_name=run_name,
                                      case_ids={c.case_id for c in cases})
        report = "Langfuse dataset run " + run_name
    else:
        results, gates, path = run_sync(runner, cases, settings, run_name=run_name)
        report = f"report: {path}"
    print(format_report(results, gates))
    print(report)
    if has_infrastructure_errors(results):
        return 3  # incomplete: not a gate failure, and not a pass
    return 0 if all_passed(gates) else 1


if __name__ == "__main__":
    raise SystemExit(main())
