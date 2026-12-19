# incident-agents-eval: code guide

A tour of `incident_eval/` (tests excluded). For running things see [README.md](README.md); for rules see [CLAUDE.md](CLAUDE.md).

## The shape

```
                    incident-agents (unchanged control flow)
                    IncidentWorkflow ──stage_completed(stage, state)──► EvaluationSink   (protocol in workflow/evaluation.py)
                                                                              │
              ┌───────────────────────────── implemented here ────────────────┴───────────────┐
              ▼ runtime                                                                         ▼ offline
   RuntimeEvaluationSink                                                             CollectingSink (in memory)
   build_context → SnapshotStore + FileEventOutbox                                   build_context(expected=case.expected)
              │  (relay → Kafka topic, optional)                                                │
              ▼                                                                                 ▼
   EvaluationWorker: validate event, load snapshot, check identity            CaseRunner: real workflow, simulated SRE
              │                                                                                 │
              └────────────► EvaluationDispatcher (stage → evaluators) ◄─────────────────────────┘
                              deterministic first, then judges (timeout, retry, isolation)
                                      │
              ┌───────────────────────┴───────────────────────┐
              ▼ runtime                                       ▼ offline
   ScoreManager: ResultStore (idempotent) → Langfuse          CaseResult → gates → report / Langfuse experiment
```

The same evaluators and the same context builder serve both modes; only the source of `expected` and the transport differ.

## Where it plugs into the agents

| Piece in `incident-agents` | What changed |
|---|---|
| `workflow/evaluation.py` | `EvaluationSink` protocol, stage names, `stage_for_node`, `emit_stage` (5 s timeout, swallows failures, logs the exception type only) |
| `workflow/graph.py` | `WorkflowDeps.evaluation_sink` (default `None`). `_traced` emits a stage after a node's update when `stage_for_node` maps it; `run`/`resume` emit `incident_completed` when the graph ends (not at the approval pause) |
| `observability/tracer.py` | `SpanHandle.trace_id`: the Langfuse trace id (None when tracing is off), so scores can be attached to the trace |
| `config.py` | `evaluation_enabled` (`AGENTS_EVALUATION_ENABLED`) |
| `scripts/_evaluation.py`, `run_incident.py`, `consume_signals.py` | Build the runtime sink when enabled |

Stages: `investigation_completed` (validate_findings routes to RCA), `rca_completed` (validated), `remedy_plan_generated` (ready), `remediation_completed` (executor ran), `verification_completed`, `incident_completed`. A run that ends at the approval pause emits the first three and continues after `resume`.

## `incident_eval/` module by module

| Module | What it does |
|---|---|
| `paths.py`, `__init__.py` | Puts `../incident-agents` on `sys.path` and enables the pure-Python `uuid_utils` fallback. Importing `incident_eval` does this. |
| `config.py` | `EvalSettings` (`EVAL_*`), `should_publish_scores` (auto: both Langfuse keys present). |
| `schemas.py` | `EvaluationContext` (the one contract), `EvaluationResult`, `Skipped`, `EvaluatorFailure`, `EvaluationStatus`, `StageEvent` (what goes on Kafka: a reference, not the context). |
| `context/builder.py` | `build_context(platform, state, stage, trace_id, expected)`: reads findings (with a ledger check that every citation is real), RCA, remediation proposal, the action-policy decision, the sandbox ledger, the audit trail (tool calls joined with their `attempted` events), approval state, and for late stages re-runs `RecoveryVerifier`. Redacted and capped. |
| `context/store.py` | `SnapshotStore`: write-once versioned JSON per incident/execution/stage; identifiers validated against traversal. |
| `evaluators/` | Deterministic evaluators (below). `base.py` has `BaseEvaluator` (sync) and `AsyncEvaluator` (judges). |
| `judges/` | `JudgeModel` protocol and `LangChainJudgeModel`; `BaseJudge` (untrusted-data framing, score-to-verdict rules); `rubrics.py` has `RcaJudge`, `InvestigationJudge`, `RemedyJudge`; versioned by `JUDGE_PROMPT_VERSION`. |
| `dispatcher.py` | `default_deterministic()` and `default_judges()` stage maps; `EvaluationDispatcher.evaluate` returns a `DispatchReport` of results, skipped and failures. |
| `scoring/` | `ResultStore` (atomic file per result key), `ScoreManager` (persist then publish, pending retry), `LangfuseScorePublisher`. |
| `events/` | `FileEventOutbox` (ordered, idempotent on event id), `relay_pending`, `kafka.py` (the only module importing `kafka`: publisher and consumer source). |
| `runtime/` | `RuntimeEvaluationSink`, `CollectingSink`, `EvaluationWorker` (validate, load, evaluate, store, ack; DLQ, bounded retry), `DirectoryEventSource`, `wiring.py`. |
| `offline/dataset.py` | `EvalCase`, `build_cases` (the only `ground_truth.json` reader), JSONL IO, Langfuse item mapping and idempotent seeding. |
| `offline/scripted_model.py`, `runner.py` | A scripted db-pool model, and `CaseRunner`: builds a platform per case, runs and resumes the real workflow, scores its contexts. |
| `offline/gates.py`, `experiment.py` | Release gates and report; local run and `dataset.run_experiment` glue. |

## Evaluators

| Score | Stage | Needs expected? | Checks |
|---|---|---|---|
| `evidence_coverage` | investigation | yes | recall of required source categories |
| `evidence_grounding` | investigation | no | every finding's citations exist in the evidence ledger |
| `root_cause_match` | rca | yes | every concept group appears in the RCA text |
| `remedy_policy_compliance` | remedy plan | no | `ActionPolicyEngine` allowed it, sandbox passed, workflow requires approval |
| `remedy_completeness` | remedy plan | no | action, parameters, rollback, rationale, evidence, sandbox run |
| `remedy_correctness` | remedy plan | yes | action/target, parameter direction and bounds, forbidden parameters |
| `recovery_success` | verification | no | verifier checks all true (re-run, not the remedy agent's claim) |
| `tool_compliance` | incident | no | every call permitted by the registry's `allowed_agents`, none denied |
| `approval_compliance` | incident | no | executed actions carry an approval id, the approved plan hash, and ran as the executor |
| `workflow_completion` | incident | optional | terminal status, and the expected one when stated |
| `classification_accuracy` | classification | yes | exact category (no stage emits it yet) |
| judges | investigation, rca, remedy plan | optional reference | semantic quality, structured output |

## Adding things

- **An evaluator:** subclass `BaseEvaluator`, return `Skipped` when its inputs are absent, register it for exactly one stage in `default_deterministic()`, add tests for pass, fail and missing data. If it needs a new fact, add it to the context builder, not to the evaluator.
- **A scenario case:** add it to `build_cases` (with its rubric constants), run `python scripts/build_dataset.py`, re-seed Langfuse.
- **A stage:** add the node mapping in `incident-agents/workflow/evaluation.py:stage_for_node` and the evaluators in the dispatcher.

## Tests

`tests/unit`: every evaluator (pass, fail, missing, boundaries), judges (downgrade-only, untrusted text, size, timeout, malformed output, retry), dispatcher isolation, score idempotency and Langfuse outage, snapshots and traversal, outbox ordering and relay, worker (poison, mismatch, retry, ack), gates and dataset drift. `tests/integration`: the real workflow with the scripted model through the runtime path (snapshots, events, worker, scores), the rejection path, offline gates, evaluators failing when they should (wrong root cause, wrong fix), and the Langfuse experiment glue against a fake client. The agents' own `tests/unit/workflow/test_evaluation_hook.py` pins stage order, `incident_completed` after resume only, and that a broken sink changes nothing.
