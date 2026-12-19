# CLAUDE.md — incident-agents

This file provides guidance to Claude Code (claude.ai/code) when working in `incident_management/incident-agents/`. Project-wide conventions are in [../CLAUDE.md](../CLAUDE.md). Agent rules are in [../.claude/rules/agents.md](../.claude/rules/agents.md).

## Purpose

LLM-powered agents that perform root cause analysis and propose remediations (config diffs, runbook steps). Inputs come from `../incident-simulator/`: telemetry in `sample-output/<scenario>/` (`metrics.json`, `logs.ndjson`) and context in `topology/services.yaml`, `runbooks/`. **Never** read or pass `ground_truth.json`: the telemetry catalog only ever opens `metrics.json` and `logs.ndjson`.

## Status

Implemented: the deterministic **platform layer** (guardrails, tool platform, memory, context engine) and, on top of it, the **agents and workflow** from the agents HLD/LLD (`incident_management_agents_hld_lld_master_metrics_logs_rca_remedy.md`): Master, Metrics, Logs, Infrastructure, RCA and Remedy agents, the shared `AgentRunner`, a LangChain tool-loop `ReasoningModel`, the LangGraph workflow with a human-approval interrupt, the separate remediation executor and a deterministic recovery verifier. The agents have only been run against a scripted fake model in tests; no real LLM run has been done. It also has an optional **Langfuse tracing layer** (`observability/`, off by default) and **Langfuse prompt management** (`prompt_management/`, local prompts by default). Active memory can run on Redis behind Sentinel (`memory/redis_active_memory.py`, off by default). An optional read-only **evaluation hook** (`workflow/evaluation.py`) lets the sibling `../incident-agents-eval/` observe stage completions (off by default). Not implemented yet: the PostgreSQL+pgvector store implementations, and the traces tool (the simulator has no traces). `intake/` consumes `incident.signals` (`scripts/consume_signals.py`): it maps each firing `signal.received` event to a workflow run, deduping on `event_id`, and maps the alert name to a simulator scenario for telemetry. A run that needs approval stays pending, since no approval API exists yet. The design is the guardrails/tools/context/memory HLD+LLD document (`incident_management_guardrails_tools_context_memory_hld_lld.md`), which is not yet committed to this repo; it should be added under `docs/`.

**Everything here is POC simulation**: the stores, the lexical similarity, the simulator-backed adapters, the sandbox and the remediation "executor" are simulated, not production integrations. The durable store and evidence ledger are in-memory implementations of `Protocol`s (`memory/protocols.py`), and active memory is in-memory unless `AGENTS_ACTIVE_MEMORY_BACKEND=redis`. They mirror the Redis key design and TTLs and PostgreSQL's validated-only search and atomic upsert, so real stores can be swapped in without touching callers. Lexical similarity (`memory/similarity.py`) stands in for pgvector distance.

## Commands

Run from this folder (Python 3.13 locally, 3.14 target):

```
python -m pip install -r requirements-dev.txt
python -m pytest -v
```

Tests need no network, Redis server, PostgreSQL or LLM (Redis is `fakeredis`; `tests/integration/test_redis_sentinel_live.py` runs only with `AGENTS_TEST_REDIS_SENTINELS` set). Ruff and a type checker are not configured in the repo yet, so none have been run here.

`config.py` is the only module that reads the environment. Each `PlatformSettings` field maps to `AGENTS_<FIELD>`: `ENVIRONMENT`, `SIMULATOR_ROOT` (default: the sibling `../incident-simulator`), `MAX_TOOL_CALLS_PER_EXECUTION`, `MAX_TOOL_OUTPUT_CHARS`, `MAX_INCIDENT_PAYLOAD_BYTES`, `MAX_INVESTIGATION_WINDOW_HOURS`, `ACTIVE_INCIDENT_TTL_SECONDS`, `AGENT_SCRATCHPAD_TTL_SECONDS`, `APPROVAL_TTL_SECONDS`, `DEPENDENCY_TIMEOUT_SECONDS`, `MODEL_WINDOW_TOKENS`, `INSTRUCTION_RESERVE_TOKENS`, `OUTPUT_RESERVE_TOKENS`, `EVALUATION_ENABLED`, `TRACING_ENABLED`, `TRACING_CAPTURE_CONTENT`, `TRACING_ENVIRONMENT`, `APPROVAL_WAIT_SECONDS`, `PROMPT_SOURCE` (`local`|`langfuse`), `PROMPT_LABEL`, `PROMPT_CACHE_TTL_SECONDS`, `PROMPT_FETCH_TIMEOUT_SECONDS`, `PROMPT_NAME_PREFIX`, `ACTIVE_MEMORY_BACKEND` (`memory`|`redis`), `REDIS_SENTINELS` (`host:port,...`), `REDIS_SENTINEL_MASTER_NAME`, `REDIS_PASSWORD`, `REDIS_SENTINEL_PASSWORD`, `REDIS_ADDRESS_MAP` (`advertised=actual,...`), `REDIS_SOCKET_TIMEOUT_SECONDS`, `REDIS_MAX_CONNECTIONS` (plus the agent-layer limits listed in `config.py`). Invalid values fail at startup with a pydantic `ValidationError`. The only secrets read are the optional `REDIS_PASSWORD` and `REDIS_SENTINEL_PASSWORD` (`SecretStr`, never logged). `pytest.ini` and `conftest.py` put this folder on the path, so no `PYTHONPATH` is needed. `bootstrap.build_platform()` is the composition root.

## Structure

| Package | Responsibility |
|---|---|
| `contracts/` | Frozen Pydantic contracts: evidence, findings, RCA, incident, remediation proposal/approval, trusted agent ids |
| `guardrails/` | Redaction, injection flagging, input/query/output guardrails, agent-output (finding/RCA) validation, action policy, plan-hash approval |
| `tool_platform/registry` | `ToolMetadata`, `ToolRegistry` (frozen after startup), `register_tool`, `validate_registry` |
| `tool_platform/gateway` | `ToolGateway` (the mandatory boundary), `ToolPolicyEngine`, `ActionGate`, audit service |
| `tool_platform/discovery` | Least-privilege discovery and `GatewayTool` wrappers (`to_langchain()` is optional) |
| `tool_platform/adapters` | Simulator-backed metrics, logs, infrastructure, remediation, memory adapters |
| `tool_platform/tools` | One module per tool family, registered by `catalogue.build_registry` |
| `memory/` | Active store (in-process or Redis via Sentinel), durable store (Postgres-style), evidence ledger, `MemoryService`, `ConsolidationService`, runbook loader |
| `context_engine/` | Profiles, providers, ranker, compressor, token budget, assembler, `ContextBuilder`, prompt rendering |

## Registered tools (17, simulator-backed)

| Category | Tool | Allowed agents |
|---|---|---|
| metrics | `get_db_pool_metrics`, `query_prometheus` (allowlisted metric names only) | metrics investigator |
| logs | `search_application_logs` | logs investigator |
| infrastructure | `get_pod_status` | infrastructure analyst, verification |
| infrastructure | `get_deployment_history` | infrastructure analyst |
| memory (read) | `get_incident_context`, `get_agent_summary`, `get_incident_timeline` | all reasoning agents |
| memory (read) | `get_recent_findings` | master, investigators, RCA, remedy, verification |
| memory (read) | `search_historical_incidents` | master, investigators, RCA |
| memory (read) | `search_validated_rca` | master, RCA, remedy |
| memory (read) | `search_runbooks` | remedy |
| memory (read) | `get_remediation_history` | remedy, verification |
| memory (write) | `save_agent_finding` | RCA (investigators are allowed by policy but not offered it: `AgentSpec.excluded_tools`, the runner persists their findings and summary) |
| memory (write) | `save_agent_summary` | all reasoning agents (not offered to investigators, see above) |
| remediation | `simulate_remediation` | remedy |
| remediation | `apply_approved_remediation` | executor only |

## Agents and workflow

| Package | Responsibility |
|---|---|
| `llm/` | `ReasoningModel` protocol; `LangChainReasoningModel` (bounded tool loop, final answer as a `submit_final_answer` tool that is forced on the last step and after a prose reply, tools run via `GatewayTool`); `build_chat_model` (`AGENTS_LLM_MODEL=provider:model`) |
| `agents/` | `AgentRunner` (context, least-privilege tools, timeout, bounded retry on transient errors, `AgentResult` envelope), `master`, `investigators` (metrics/logs/infrastructure), `rca`, `remedy`, `prompts`, `outputs` |
| `executor/` | `RemediationExecutor`: the only caller of `apply_approved_remediation`; never given to an LLM |
| `verification/` | `RecoveryVerifier`: simulator-only projection of pool utilization against `AGENTS_RECOVERY_MAX_POOL_UTILIZATION_PERCENT` |
| `observability/` | `Tracer` protocol, `LangfuseTracer`, `NoopTracer` (default), `RecordingTracer` (tests), `TracingAuditService`, `build_tracer` |
| `prompt_management/` | `PromptProvider` protocol, `LocalPromptProvider`, `LangfusePromptProvider`, `validate_prompt_text`, `sync_prompts` and the `python -m prompt_management` sync command |
| `workflow/` | `IncidentWorkflow` (LangGraph): validate, plan, parallel `Send` fan-out, findings gate, RCA, remedy, approval `interrupt`, executor, verification, consolidation, escalation |

Use: `wf = IncidentWorkflow(WorkflowDeps(platform, model, approvals, clock))`, `await wf.run(payload)` runs until END or the approval interrupt, then `await wf.resume(incident_id, approved=..., approved_by=..., plan_hash=...)`. The thread is the incident id (one run per incident): a payload with a missing or malformed `incident_id` is escalated without running, and a redelivered incident returns its existing state with `already_started=True` instead of re-running. `plan_hash` must echo the hash shown in the interrupt payload, so a decision is bound to what the approver saw. `approvals` is the human-in-the-loop layer's approval service; `resume` must only be called by an authenticated approval API (nothing here authenticates `approved_by`, which only has to be non-empty and not an agent identity).

Rules the workflow enforces (tests in `tests/unit/workflow` and `tests/unit/agents`):
- The LLM only proposes. Master's plan is validated (registered investigators only, no duplicates, metrics and logs mandatory) and replaced by a deterministic default plan if rejected.
- Investigator findings may cite only evidence ids returned by tool calls in that run; ungrounded findings are dropped, and a task with none fails. Mandatory categories missing after the round limit escalate; RCA never runs on incomplete mandatory evidence.
- RCA confidence never validates: `MemoryService.validate_and_store_rca` decides. A rejected RCA is retried with validator feedback up to `max_investigation_rounds`, then escalated. Remedy never runs without a validated RCA.
- Remedy environment comes from incident metadata, never the model. Policy and the sandbox dry-run (through the gateway) must pass; retries are bounded (`max_remedy_attempts`). Citations the model got wrong (the RCA id, a retyped or invented id) are dropped; the proposal is rejected as `ungrounded_evidence` only when none is grounded. Retry feedback names the fix for known reasons (`agents.remedy.feedback_for`), and the prompt states the exact parameter shapes.
- Approval: `approval_request` re-checks the plan hash and stores a deadline (`AGENTS_APPROVAL_WAIT_SECONDS`, default 24 hours), then `approval` pauses with `interrupt`. A resume is refused (and the incident escalated) when its `plan_hash` differs, the approver is empty, or the deadline has passed. The approval record is issued by the injected service (agent identities refused), and the executor re-checks everything in `ActionGate`. The remedy node always routes through approval; there is no unapproved route to the executor.
- A failed verification is never marked resolved (`RECOVERY_FAILED`, escalated). Only verified outcomes are consolidated.
- Provider failures are data: `LangChainReasoningModel` classifies 408/409/429/5xx, timeouts and connection errors as transient (retried with backoff), maps everything else to a non-retryable `provider_error`, and drops the provider's message (it can embed keys). `AgentRunner` has a last-resort handler that returns a failed `AgentResult` (type logged, never the message). Cancellation still propagates.
- A memory-store outage in any node sets `halted` and escalates (parallel investigator branches record a failed task instead), so an outage never crashes the graph or yields a partial success.
- A rejected `submit_final_answer` is fed back to the model as value-free validation errors and the answer tool is forced, up to `MAX_ANSWER_REPAIRS` (2) times, before the run fails `invalid_output`. A finding's `evidence_refs` are de-duplicated and capped at 20 before validation; an empty list is still rejected. `GatewayTool` replaces any model-sent `incident_id` with the trusted context's, and `search_application_logs` truncates to 80% of `AGENTS_MAX_TOOL_OUTPUT_CHARS` (`truncated: true`) instead of failing with `output_too_large`.
- `RcaAgent.analyse` and `RemedyAgent.propose` each log one INFO line with their final output (`rca_result`, `remedy_result`): ids, status, reasons, confidence, action, target, parameters, and redacted, one-line, 800-character-capped prose (`agents.runner.log_excerpt`). Nothing configures logging except `scripts/consume_signals.py`; call `logging.basicConfig(level=logging.INFO)` elsewhere to see them.
- Mid-loop tool results are escaped with `neutralize_delimiters` and wrapped in `<untrusted_data>` before the model sees them, like the initial context.
- Partial evidence: after the round limit RCA runs only if metrics and logs are covered, and it is then required to cite only the categories that actually completed.
- Graph state holds ids, statuses and small dicts as plain JSON values; parallel branches write only reducer-backed keys.

Evaluation hook: `WorkflowDeps.evaluation_sink` (default `None`) takes an `EvaluationSink` (`workflow/evaluation.py`). The workflow calls `sink.stage_completed(stage, state, langfuse_trace_id=...)` after `validate_findings` hands over to RCA (`investigation_completed`), a validated RCA (`rca_completed`), a ready remedy (`remedy_plan_generated`), the executor node (`remediation_completed`), `recovery_verify` (`verification_completed`) and when the graph ends, not at the approval pause (`incident_completed`). `emit_stage` has a 5 s timeout and swallows every failure (logging only the exception type), so a sink can never change routing, approval or the result. The workflow imports no evaluation code: `scripts/_evaluation.py` builds the sink from `../incident-agents-eval` only when `AGENTS_EVALUATION_ENABLED=true`. `SpanHandle.trace_id` exposes the Langfuse trace id (None when tracing is off) so scores can be attached to the trace. See `../incident-agents-eval/README.md`.

Tracing (Langfuse): set `AGENTS_TRACING_ENABLED=true` and the SDK's own `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_BASE_URL`/`LANGFUSE_HOST` (this project never reads or logs them). Pass `LangChainReasoningModel(chat, platform.tracer)` so model calls are traced, and call `platform.tracer.flush()` before a short-lived process exits. Span tree per `run`/`resume` call, grouped into one Langfuse session per incident id: `incident_workflow.run|resume` > `node:<name>` > `agent:<id>` > `llm_call` (generation: model, token usage, tool names) and `tool:<id>` (from the audit event: agent, outcome, error code, duration, plan hash). Scores on the root span: `incident_recovered`, `incident_escalated`, `rca_validated`, `recovery_verified`, `master_plan_fallback`. Privacy rules (tested): structural metadata only (ids, statuses, counts, codes) unless `AGENTS_TRACING_CAPTURE_CONTENT=true`, which adds prompts, model replies and agent output, always redacted and capped at 4000 characters; with content capture off, tool arguments and results are never sent (`tool:<id>` spans carry only argument names, outcome, code, duration and plan hash); with capture on, redacted and capped tool-call arguments and tool results appear in `llm_call` input and output; exceptions are recorded by type only; the approval interrupt is not an error; any tracer failure is swallowed and logged, so tracing cannot change workflow behaviour. Audit remains authoritative: if it fails, the call fails and nothing is traced.

Prompt management (Langfuse): the six agent prompts in `agents/prompts.py` (`DEFAULTS`) are the repository defaults. With `AGENTS_PROMPT_SOURCE=langfuse` (and the SDK's `LANGFUSE_*` variables), `AgentRunner` fetches `incident-agents/<agent_id>` by label (default `production`) through `LangfusePromptProvider`, using the SDK cache (`PROMPT_CACHE_TTL_SECONDS`, stale-while-revalidate) in a worker thread. A missing prompt, an outage, a non-text prompt or one that fails `validate_prompt_text` (empty, over 20000 characters, or missing the `<untrusted_data>` rule) falls back to the local default, so agents always run; only reason codes are logged, never prompt text. `AgentResult` and the `agent:<id>` span record `prompt_name`, `prompt_version` and `prompt_source` (`langfuse`, `local` or `fallback`; local text reports `PROMPT_VERSION`), and each `llm_call` generation is linked to its Langfuse prompt version. `AGENTS_PROMPT_LABEL=latest` is rejected (it would serve unreviewed versions), and the sync command refuses `production` and `latest` in any case, printing the reason and exiting with status 2 (the dry run also needs working `LANGFUSE_*` credentials, otherwise it exits 2). If `AGENTS_PROMPT_SOURCE=langfuse` but the Langfuse client cannot start, `build_platform` logs a warning and uses the local provider, so results then report `prompt_source="local"` rather than `fallback`. Prompts are not the security boundary: the Gateway and guardrails still enforce permissions, but Langfuse write access still lets someone change agent instructions, so restrict it and promote versions by label deliberately. `python -m prompt_management` shows which local defaults differ from Langfuse (dry run); `--apply` creates new versions labelled `staging` (`--label` to change; `production` is refused). Promotion to `production` is a human action in Langfuse. Changing a local prompt means bumping `PROMPT_VERSION`, and `ScriptedModel` in the tests keys handlers by prompt text.

Simulation limits: the verifier's pool-utilization model uses peak `db_active_connections` only and has no model for `restart_pod` or `scale_replicas` (those fail closed). The checkpointer defaults to in-memory. Approver authentication is the caller's job.

## Rules the code enforces (keep them true)

1. **Every tool call goes through `ToolGateway.execute`.** Order: tool lookup, call budget, authorization, bind and validate arguments, query limits, action gate (mutating tools), handler with timeout, output validation and redaction, evidence ledger, audit. Failures return a structured `ToolResult` with a safe message, never a stack trace.
2. **Identity and scope come from `ToolExecutionContext`**, built by trusted code. Tool inputs use `extra="forbid"`, so an LLM cannot assert `agent_id` or `approval_id`. `incident_id` and `environment` arguments must match the context or the call fails with `scope_violation`.
3. **Handlers are `async def handler(args, context)`.** This differs from the HLD sketch (`**validated_args`) because trusted identity (for example the saving agent's id) must reach the handler without being an LLM argument.
4. **Evidence IDs are deterministic and only come from tools.** The gateway records them in the evidence ledger. Findings, RCA and remediation `evidence_refs` are validated against the ledger for the same incident, so a model cannot cite a fabricated reference.
5. **Memory write tools** (`save_agent_finding`, `save_agent_summary`) are `read_only=False` but not infrastructure mutations (`ToolMetadata.mutates_infrastructure`). Only tools that mutate infrastructure are executor-only and pass through `ActionGate`.
6. **Remediation:** the Remedy Agent can only `simulate_remediation`, and only after a validated RCA exists and with evidence refs. `apply_approved_remediation` is registered for `remediation_executor` alone. For every executable action (`restart_pod`, `scale_replicas`, `update_config`) `ActionGate` re-checks policy, a passed sandbox simulation for the plan hash, and a **verified, single-use** approval bound to the exact action (`compute_plan_hash`, which includes the rollback plan). A non-null `approval_id` alone is never accepted. Mutating calls write an `attempted` audit event (with `approval_id` and `plan_hash`) before running and fail closed if it cannot be written. A timeout on a mutating tool is not marked retryable.
   Approvals come from `guardrails.InMemoryApprovalService` (server-generated ids, `approved_by` may not be an agent id). It is created by the human-in-the-loop layer and passed to `build_platform`, so `Platform` cannot issue approvals.
7. **Unavailable is not empty.** Store outages raise `MemoryUnavailableError`; the context builder lists the failed source in `AgentContext.unavailable_sources`, and tools return `dependency_unavailable` or `telemetry_unavailable`. The deployment-history tool emits "no deployments" evidence only when the history is actually known.
8. **Context is data, not instructions.** `render_context_for_agent` puts trusted rules first and all incident content in one escaped `<untrusted_data>` block. Injection detection only sets `suspicious` flags. It is not the control.
9. **Durable knowledge:** searches return validated records only, scoped to the incident's service, excluding the current incident. Consolidation requires independent verification and a validated RCA, writes atomically, and uses ids derived from the incident, so retries upsert.

## Redis key design

Implemented by `RedisActiveMemory` (Sentinel, Lua for the atomic steps) and mirrored by `InMemoryActiveMemory`. Redis outages raise `MemoryUnavailableError`, never an empty result; local topology is in `docker-compose.yml` (see the README).

`incident:{id}:metadata|summary|findings|events|events:seq|rca`, `incident:{id}:{context|baseline|simulator_state|remediation_status|agent_status}` (the allowlisted sections in `memory/keys.py`), `agent:{agent}:session:{id}`. Every key has a TTL: 7 days for incident keys (refreshed on write and on resolution), 1 hour for the agent scratchpad (refreshed on write). Events are capped at 1000 and findings at 500 per incident.

## Adding a tool

Add an input model (extends `ToolInput`) and output model (extends `ToolOutput`), register the handler in the matching `tools/*_tools.py` with `tool_metadata(...)`, and list the allowed agents explicitly. Add gateway tests for unauthorized agents, invalid arguments and (for telemetry) prompt-injection text. `validate_registry` runs at startup and rejects inconsistent metadata.

## Known gaps

Against [../.claude/rules/agents.md](../.claude/rules/agents.md): `AgentResult`, per-run timeout, bounded retries, `trace_id` and the fake-LLM test approach now exist. `schema_version` now exists on the plan and result envelope; still open on the `agents/outputs.py` models, and no real-LLM run yet (evaluation lives in `../incident-agents-eval/`).

- Open follow-ups from the pre-commit specialist reviews (not fixed; none is a critical or high security finding): a run-wide deadline and token/cost budget (the per-attempt timeout and retries multiply, and the tool-loop history is resent each step; roughly 176 model calls is the default worst case); non-retryable task failures are re-dispatched like retryable ones; tool calls within one model step run serially; `sanitize` runs synchronously and is costly with content capture on; `Platform` is typed with the in-memory store classes and agents depend on the whole `Platform` instead of narrow collaborators; `# type: ignore` markers in `agents/runner.py`, `agents/master.py`, `agents/investigators.py`, `observability/audit.py`; approval has no authentication and no durable pause (in-memory checkpointer loses a paused run on restart; a crash between consuming an approval and checkpointing the result could escalate an applied change); a remote Langfuse prompt only has to contain the `<untrusted_data>` marker; the Langfuse host scheme is not checked; tracer failures log at DEBUG; `RecordingTracer` lives in production code; unused `IncidentStatus` names (`INVESTIGATION_PLANNED`, `REMEDY_PLANNED`); test gaps for restart-then-resume, double resume, concurrency of parallel investigators, prompt-injection fixtures end to end, and the Redis scenario. `.claude/rules/agents.md` and `orchestration.md` still say the graph does not exist.
- Kafka intake (`intake/`): tested only with a fake consumer, no real-broker test; a message whose handling raises is committed without retry or dead-letter; the `event_id` dedupe set is in memory; ingested alerts map to simulator sample telemetry by alert name (`ALERT_SCENARIOS`), so other alerts are rejected; a run paused for approval cannot be resumed from the consumer and is lost when it stops.
- PostgreSQL/pgvector store implementations (the Protocols are ready). The Redis store is tested with `fakeredis` and once by hand against the compose Sentinel topology (a master failover recovered in about 6 seconds); it has no automated failover test, no TLS option and no Redis ACL user, and the compose Redis has no password.
- Traces tool and traces investigator evidence.
- Rate-limit counters, the audit log (ring buffer of 10k events), the evidence ledger (1000 incidents, LRU) and the parsed-file cache (8 files, LRU) are bounded but in-process. Durable audit and approvals belong in PostgreSQL, not Redis, before real use.
- `InMemoryApprovalService` only rejects agent identities as approvers; a real approval service must authenticate a human approver. `ToolExecutionContext` is trusted by construction: nothing signs it, and the gateway does not yet compare `context.environment` with the incident's own environment or check `user_identity`.
- Per-tool call concurrency and shared fan-out limits across concurrent `build_context` calls are not enforced yet; add semaphores when real stores land.
- The call budget is spent before authorization, so denied probes consume it.
- Blocking file parsing runs in a worker thread (`ParsedFileCache`), but files over 100 MB are refused rather than streamed.
- Token counts are a four-characters-per-token estimate.
- Tracing is implemented for Langfuse only and has not been run against a live Langfuse server (the SDK was only smoke-tested without credentials). Prompt management has been tested only against fake clients, not a live Langfuse server; evaluations and datasets live in `../incident-agents-eval/` and are also only tested against fakes. Langfuse prompt variables/composition and chat-type prompts are not used (prompts are plain text, compiled with no variables). Each `run`/`resume` is a separate trace (grouped by session), not one trace across the approval pause. The audit events carry `correlation_id` and `execution_id` for that.
