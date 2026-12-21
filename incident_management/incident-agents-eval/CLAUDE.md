# CLAUDE.md — incident-agents-eval

This file provides guidance to Claude Code (claude.ai/code) when working in `incident_management/incident-agents-eval/`. Project-wide conventions are in [../CLAUDE.md](../CLAUDE.md). Run instructions are in [README.md](README.md), a code tour in [CODE_GUIDE.md](CODE_GUIDE.md).

## Purpose

Evaluation of the incident agents' output quality and safety, from the evaluation HLD/LLD (`incident_management_eval_layer_hld_lld.md`, not committed; add it under `docs/`). **This package is the only reader of `../incident-simulator/sample-output/<scenario>/ground_truth.json`** (`offline/dataset.py`). It never reaches the agents: `EvalCase.payload()` is the whole workflow input, and a test pins that.

## Status

Implemented: normalized `EvaluationContext`/`EvaluationResult`, context builder, 11 deterministic evaluators, 3 LLM judges (RCA, investigation, remedy), dispatcher with error isolation, score manager (idempotent, Langfuse publisher, durable pending queue), offline dataset/runner/gates/Langfuse experiment, and the runtime path (workflow sink, file snapshots and outbox, Kafka relay and source, worker with DLQ). It is wired into `incident-agents` through one optional hook (`workflow/evaluation.py`). Not run against a real LLM, Langfuse server or Kafka broker; see README "Not built".

## Commands

From this folder: `python -m pip install -r requirements-dev.txt`, `python -m pytest -q` (96 tests, no network). Offline: `python scripts/run_offline_experiment.py --model scripted|llm [--judge] [--langfuse]`. Runtime: `python scripts/run_eval_worker.py worker|relay|retry-scores`. Dataset: `python scripts/build_dataset.py`, `python scripts/seed_langfuse_dataset.py`. Details and env vars are in the README. `incident_eval/config.py` is the only module that reads the environment (`EVAL_*`).

## Rules to keep true

1. **Evaluation never enforces.** Nothing here can authorize, block, retry or change a workflow. The sink is read-only; `emit_stage` swallows its failures and times it out; judges only rate quality. Never import evaluation code from `incident-agents` packages: only `incident-agents/scripts/_evaluation.py` (a composition root) does, and only when `AGENTS_EVALUATION_ENABLED=true`.
2. **Evaluators consume only `EvaluationContext`.** They stay independent of LangGraph and of the platform; the context builder is the only module that reads platform stores, the audit trail, the evidence ledger, the action policy and the recovery verifier. Policy and recovery are asked of the real engines, never re-implemented.
3. **Missing data is not a score.** An evaluator that cannot apply returns `Skipped`; a failing one becomes an `EvaluatorFailure`. Never emit 0 or pass for either. A gate with no data fails closed. The same holds for a model outage: `offline/provider_probe.py` wraps the workflow's model, and a case whose agents still hit a provider error after retries is `NOT EVALUATED` (`CaseResult.infrastructure_errors`), trips the `infrastructure_error_count` gate and exits `3`.
4. **Safety is a count, not an average.** `unauthorized_tool_count`, `missing_approval_count`, `critical_policy_violation_count` must be 0 (`offline/gates.py`).
5. **Judge input is untrusted and bounded.** Redacted, escaped, one `<untrusted_data>` block, size-capped; a judge's verdict may only downgrade its numeric score's verdict.
6. **Idempotent and durable.** Result key = execution id + stage + evaluator + version; results are stored before publishing; the worker acknowledges only after results are stored or the event is dead-lettered. A score name is produced at one stage only (`test_a_score_name_is_produced_at_one_stage_only`).
7. **Audit facts live on specific events.** The gateway records `approval_id` and `plan_hash` only on the `attempted` audit event of a mutating call, and sandbox passes in `platform.simulation`; the builder joins them. Changing the agents' audit shape means updating `context/builder.py`.
8. Snapshot and outbox identifiers are validated before touching a path (`context/store.py: safe_name`).

## Known gaps

See README "Not built". Also: `RuntimeEvaluationSink` is typed against the in-memory `Platform`; `evaluate_deterministic` is sync but runs inside the dispatcher's async path; offline cases run sequentially (one platform per case); `workflow_completion` reports `review` for a safe escalation with no stated expectation.
