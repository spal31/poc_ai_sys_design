# incident-agents: code guide

This guide explains every package in `incident-agents/` (tests excluded), how a request flows through it, and how the modules depend on each other. For commands, settings and the rules the code enforces see [CLAUDE.md](CLAUDE.md). For agent rules see [../.claude/rules/agents.md](../.claude/rules/agents.md).

**What exists today.** Two layers. The deterministic *platform layer*: guardrails, a tool gateway with tools, active and durable memory, and a context builder. On top of it, the *agent layer*: Master, Metrics, Logs, Infrastructure, RCA and Remedy agents, a LangChain tool-loop model wrapper, a LangGraph workflow with a human-approval pause, a separate remediation executor, a recovery verifier, an optional Langfuse tracing layer and optional Langfuse prompt management. An *intake layer* (`intake/`) feeds the workflow from the Kafka topic `incident.signals`. The agent layer has only been run against a scripted fake model in tests, never a real LLM. Stores, the sandbox and the executor's target are in-process simulations behind interfaces, so real implementations can replace them. Active memory already has a Redis (Sentinel) implementation, selected by config; PostgreSQL does not exist yet.

**The core idea.** The LLM only *requests* things. Deterministic code decides what is allowed, what context the model sees and what gets stored. Nothing the model writes can change its own identity, scope or permissions.

## The big picture

```
                        LangGraph nodes (workflow/)
                                  │
          ┌───────────────────────┼─────────────────────────┐
          │ before the agent runs │ while the agent runs    │ human-in-the-loop (separate)
          ▼                       ▼                         ▼
   ContextBuilder          GatewayTool.ainvoke        InMemoryApprovalService.approve
   context_engine/         tool_platform/discovery    guardrails/approval.py
          │                       │                         │ approval_id (server-made)
          │ reads                 ▼                         │
          │            ┌──────── ToolGateway.execute ───────┼──────────────────┐
          │            │ budget → lookup → authorize → bind scope + validate     │
          │            │ → query limits → (mutating: ActionGate + attempt audit) │
          │            │ → handler (timeout) → output guardrail → evidence → audit│
          │            └───────────────┬──────────────────────────────────────────┘
          │                            ▼
          │                  tool handler  (tool_platform/tools/*)
          │                            ▼
          │                  adapters (tool_platform/adapters/*)
          ▼                            ▼
   memory/ stores  ◄────────  simulator files (metrics.json, logs.ndjson),
   Active (in-process or Redis) topology, runbooks, simulated remediation state
   Durable (Postgres-style)
   Evidence ledger
```

The agent layer sits above this picture: `workflow/` nodes call `agents/`, which call the Context Builder and the Gateway. See "The agent layer" below.

Two entry points matter. The **Context Builder** is called by the application *before* an agent runs and returns one typed `AgentContext`. The **Tool Gateway** is called *during* a run, every time the model asks for a tool. They never call each other. Both read the same memory stores.

## Dependency graph between modules

An arrow means "imports". The direction is strict and there are no cycles.

```
contracts  ◄── guardrails ◄── memory ◄──────────────┐
    ▲              ▲            ▲                    │
    │              │            │                    │
    │              └────────────┼── context_engine   │
    │                           │                    │
    └───────────────────────────┴─────── tool_platform
                                                     
config ──► bootstrap ──► (wires everything; imports all platform packages)

llm ◄── agents ◄── workflow ──► executor, verification
observability ◄── (bootstrap, agents, llm, workflow)   [imports only guardrails.redaction and the audit types]
         (agents, executor, verification and workflow import bootstrap's `Platform`)
prompt_management ◄── (bootstrap, agents)   [imports nothing from this project, except its sync CLI]
intake ──► workflow, guardrails, tool_platform (telemetry catalog)   [nothing imports intake; only scripts/consume_signals.py wires it]
```

| Package | Imports from | Never imports |
|---|---|---|
| `contracts` | nothing in this project | everything else |
| `guardrails` | `contracts` | `memory`, `tool_platform`, `context_engine` |
| `memory` | `contracts`, `guardrails` | `tool_platform`, `context_engine` |
| `context_engine` | `contracts`, `guardrails`, `memory` | `tool_platform` |
| `tool_platform` | `contracts`, `guardrails`, `memory` | `context_engine` |
| `bootstrap` | all platform packages and `config` | the agent layer |
| `llm` | `pydantic`, `observability`, `guardrails.injection` and (lazily) `langchain` | `bootstrap`, stores, tools' internals |
| `agents` | `bootstrap`, `llm`, `observability`, `prompt_management`, `tool_platform`, `contracts`, `context_engine`, `guardrails`, `memory` | `workflow`, the executor |
| `prompt_management` | nothing in this project (the sync CLI imports `agents.prompts`, `config` and `observability`) | everything else |
| `observability` | `guardrails.redaction`, `tool_platform.gateway.audit_service` | `agents`, `workflow`, `memory` |
| `executor`, `verification` | `bootstrap`, `contracts`, `tool_platform`, `memory.errors` | `agents`, `llm` (so no LLM can reach them) |
| `workflow` | everything above | n/a (top of the stack) |
| `intake` | `guardrails` (inventory), `tool_platform.adapters.telemetry_source`, `workflow.state`; `kafka` only in `kafka_source.py`, imported lazily | `agents`, `llm`, anything from incident-ingestion (the event contract is parsed as plain JSON) |
| `config` | nothing | n/a (the only module that reads environment variables) |

Because `guardrails` and `memory` depend only on interfaces (`Protocol`s) such as `EvidenceLookup`, `ApprovalStore` and `ActiveMemoryStore`, any store can be swapped without touching its callers.

## Folder by folder

### `contracts/` — shared data shapes

Frozen Pydantic models. Every other package speaks in these types, so they have no dependencies.

| File | Contents |
|---|---|
| `ids.py` | `Identifier`, a constrained string (letters, digits, `_ . : -`, up to 64). Used for every id so ids cannot carry odd characters. |
| `evidence.py` | `UntrustedEvidence`: id, incident, source, content (max 1000 chars), timestamp, `suspicious` flag. `trust_level` is always `"untrusted"`. |
| `findings.py` | `AgentFinding` (at least one evidence ref, confidence 0 to 1, `contradicts`) and `ValidationStatus`. |
| `rca.py` | `RcaReport` and `RejectedHypothesis`. |
| `incident.py` | `IncidentMetadata` (service, severity, environment, investigation window) and `IncidentStatus`. |
| `actions.py` | `RemediationProposal`, `ApprovalRecord`, `SimulationResult`, `ExecutionResult`, `ActionType`, and `compute_plan_hash`. |
| `agents.py` | The trusted agent identity constants (`METRICS`, `RCA`, `REMEDY`, `EXECUTOR`, and so on) and groups such as `REASONING_AGENTS`. |

`compute_plan_hash` is the heart of approval safety. It hashes incident, remediation id, action type, target, parameters, environment and rollback plan. An approval is valid only for a plan with the same hash.

### `guardrails/` — deterministic policy, no LLM

Each file is one control. They are independent of each other.

| File | What it does |
|---|---|
| `redaction.py` | `redact_text` and `redact_value` remove passwords, tokens, JWTs, PEM keys, connection-string credentials and emails. Values under sensitive dictionary keys are replaced whole. |
| `injection.py` | `looks_like_injection` flags phrases such as "ignore previous instructions". `neutralize_delimiters` escapes `<` and `>`. Flagging is a signal only; it is never the security control. |
| `inventory.py` | `ServiceInventory`, loaded from the simulator's `topology/services.yaml`: known services, replicas, upstream and downstream. |
| `input_guardrail.py` | `IncidentInputGuardrail.validate` checks size, schema, known service and environment, window length and duplicates before an incident enters the graph. |
| `query_guardrail.py` | `QueryGuardrail` bounds time windows and result limits. For query-building tools (metrics, logs, traces, infrastructure) it also rejects strings that look like SQL or shell. Free-text fields in memory and remediation tools are bounded by their own models instead. |
| `output_guardrail.py` | `ToolOutputGuardrail` checks a tool result is the registered type, redacts it, flags injection text, enforces a size cap and extracts evidence (rejecting evidence for another incident). |
| `agent_output_guardrail.py` | `AgentOutputGuardrail` validates findings and RCA: every evidence id must exist for that incident, required categories must be present and contradictions must be acknowledged. |
| `action_policy.py` | `ActionPolicyEngine`: an allowlist of actions with risk, sandbox and approval flags and exact parameter ranges. Unknown actions, environments and parameters are denied. `delete_resource` is blocked. |
| `approval.py` | `InMemoryApprovalService` (server-generated ids, agents cannot approve, single use, expired records evicted) and `verify_approval`, which recomputes the plan hash. |
| `errors.py` | `GuardrailViolation` and its subclasses. They carry a code and a safe message, never payload values. |

### `memory/` — active and durable knowledge

Three stores with different jobs:

| Store | Role | In this repo |
|---|---|---|
| Active memory (`ActiveMemoryStore`) | Short-term, per-incident working state: metadata, findings, summaries, events, RCA, sections. Every key has a TTL. | `InMemoryActiveMemory` (default), which mirrors the Redis key design in `keys.py`, and `RedisActiveMemory` (Redis behind Sentinel), chosen by `AGENTS_ACTIVE_MEMORY_BACKEND`. |
| Durable knowledge (`DurableKnowledgeStore`) | Long-term validated history: incidents, RCA, knowledge, remediation outcomes, runbooks. | `InMemoryDurableKnowledge`, with validated-only search and atomic upserts like PostgreSQL. |
| Evidence ledger (`EvidenceStore`) | Which evidence ids tools actually returned for each incident. | `InMemoryEvidenceLedger`, bounded, first write wins. |

| File | What it does |
|---|---|
| `protocols.py` | The three store interfaces. |
| `schemas.py` | Stored models: `VersionedText`, `IncidentEvent`, `RunbookRecord`, `KnowledgeRecord`, `RemediationRecord`, `ConsolidationBundle`. |
| `keys.py` | Redis key builders and the allowlist of section names. |
| `active_memory.py` | The in-process active store: TTL emulation with an injected clock, versioned summaries (optimistic concurrency), idempotent finding writes, capped events and findings. |
| `redis_active_memory.py` | The Redis active store, same behavior as above. See "Redis active memory" below. |
| `durable_memory.py` | The durable store: searches return only validated records for the given service and exclude the current incident. |
| `similarity.py` | Lexical relevance. A stand-in for pgvector similarity. |
| `evidence_ledger.py` | The ledger described above. |
| `memory_service.py` | `MemoryService`: `save_finding` (redact, build a deterministic id, validate, store, log an event), `save_agent_summary`, and `validate_and_store_rca`. |
| `consolidation.py` | `ConsolidationService`: promotes a verified incident's validated findings and RCA into durable memory in one atomic write. Retries are safe because ids derive from the incident. |
| `runbook_loader.py` | Parses the simulator's markdown runbooks into `RunbookRecord`s. |
| `errors.py` | `MemoryUnavailableError` (store down) is deliberately separate from "no data". |

### `tool_platform/` — how agents reach anything

```
registry/    what tools exist (startup only)
discovery/   which tools an agent may see
gateway/     the single door every call goes through
adapters/    the only code that touches simulator data
tools/       one handler per tool, plus its argument and result models
```

**`registry/`**

| File | What it does |
|---|---|
| `tool_metadata.py` | `ToolMetadata` (id, category, allowed agents, risk, read-only, environments, timeout, limits). `mutates_infrastructure` is true for side-effecting tools outside the `memory` category. |
| `tool_registry.py` | `ToolRegistry` stores metadata, handler, input model and output model. It is frozen after startup. |
| `registration.py` | `register_tool` decorator and `validate_registry`: handlers must be async with `(args, context)`, inputs must forbid extra fields, mutating tools are executor-only and the executor has no read tools. |

**`gateway/`**

| File | What it does |
|---|---|
| `execution_context.py` | `ToolExecutionContext`: agent id, incident, environment, execution id, correlation id, approval id. Built by trusted code, never by the model. |
| `policy_engine.py` | `ToolPolicyEngine`: can this agent see or run this tool in this environment? Mutating tools also need an approval id. |
| `action_gate.py` | `ActionGate`: for mutating tools only. Refuses non-executable actions, re-checks policy, requires a passed sandbox simulation for the plan hash, then verifies and consumes a real approval. |
| `tool_gateway.py` | `ToolGateway.execute`: the pipeline described below. |
| `audit_service.py` | `AuditEvent` and a bounded in-memory sink. Events hold identifiers and outcomes only. |
| `results.py` | `ToolResult`: success or a structured error with a safe message. Data is marked untrusted. |
| `errors.py` | Tool errors, each with a stable code and a message that is safe to show the model. |

**`discovery/`**

| File | What it does |
|---|---|
| `discovery_service.py` | `ToolDiscoveryService.discover(context, categories)` returns only tools the trusted agent identity is allowed to use. |
| `tool_factory.py` | `GatewayTool` wraps a tool for one execution context. It holds the gateway, never the handler. `to_langchain()` builds a `StructuredTool` (optional dependency). |

**`adapters/`**

| File | What it does |
|---|---|
| `telemetry_source.py` | `TelemetryCatalog` maps incident to scenario folder. It opens only `metrics.json` and `logs.ndjson` and refuses symlinks, so `ground_truth.json` is unreachable. |
| `file_cache.py` | `ParsedFileCache`: parses files in a worker thread, once per change, with LRU eviction and a size cap. |
| `metrics_adapter.py` | Builds a per-series index and answers window statistics with a binary search. |
| `logs_adapter.py` | Parses logs, keeps allowlisted detail fields and truncates long values. |
| `infrastructure_adapter.py` | Simulated pod state (from topology) and deployment history. It reports whether history is known. |
| `remediation_adapter.py` | Simulated sandbox and executor. `SimulationLedger` remembers which plan hashes passed. |
| `memory_adapter.py`, `evidence_ids.py` | A bundle of the memory collaborators, and deterministic 128-bit evidence ids. |

**`tools/`**

| File | Tools |
|---|---|
| `metrics_tools.py` | `get_db_pool_metrics`, `query_prometheus` (allowlisted metric names only) |
| `logs_tools.py` | `search_application_logs` |
| `infrastructure_tools.py` | `get_pod_status`, `get_deployment_history` |
| `memory_tools.py` | `get_incident_context`, `get_recent_findings`, `get_agent_summary`, `get_incident_timeline`, `search_historical_incidents`, `search_validated_rca`, `search_runbooks`, `get_remediation_history`, `save_agent_finding`, `save_agent_summary` |
| `remediation_tools.py` | `simulate_remediation` (remedy agent), `apply_approved_remediation` (executor only) |
| `base.py`, `deps.py`, `catalogue.py` | Shared input and output bases, the `ToolDeps` bundle handlers receive, and `build_registry`, which registers and validates everything. |

### `context_engine/` — what the model sees

| File | What it does |
|---|---|
| `context_schemas.py` | `ContextItem` (with provenance), `ContextProfile`, and the final `AgentContext`. |
| `context_profiles.py` | `DEFAULT_PROFILES` for eight agents (which memory to read, token cap, items that must be kept, restrictions) and `ContextProfileRegistry`, which fails at startup if a profile names an unsupported retrieval type. |
| `providers/redis_memory_retriever.py` | Maps each active-memory retrieval type (findings, baseline, RCA, timeline, summaries) to a store call. |
| `providers/postgres_knowledge_retriever.py` | Same for durable knowledge. Always scoped to the incident's service. |
| `providers/evidence_retriever.py`, `incident_context_provider.py` | Evidence references, and incident plus topology metadata. |
| `context_ranker.py` | Scores items by relevance to the task, recency and trust. |
| `context_compressor.py` | Removes duplicates and fits the token budget. Must-keep items go first, and shortening keeps ids and evidence refs. |
| `token_budget_manager.py` | Reserves room for instructions and output, then caps per profile. Token counts are an estimate. |
| `context_assembler.py` | Sorts items into evidence, history, runbooks and summary, and redacts the result. |
| `context_builder.py` | `ContextBuilder.build_context`: the orchestrator of the steps above. |
| `rendering.py` | `render_context_for_agent`: trusted rules first, then all incident content inside one escaped `<untrusted_data>` block. |

### `llm/` — the only door to a model

| File | What it does |
|---|---|
| `protocol.py` | `ReasoningModel` protocol (`run(system_prompt, user_prompt, tools, output_model, max_steps, prompt_ref=None)`; `prompt_ref` is the Langfuse prompt object, used only to link the generation), `ModelRun` (validated output plus the evidence ids tool calls returned in that run), `ModelTransientError` (retryable) and `ModelOutputError` (never retried). |
| `langchain_model.py` | `LangChainReasoningModel`: a bounded loop. It binds the discovered tools plus a `submit_final_answer` tool whose schema is the output model. Each tool call runs through `GatewayTool.ainvoke`, so it goes through the Gateway. A tool name that was not discovered is never executed. Plain-text replies, invalid structured output and exceeding the step limit raise `ModelOutputError`. `build_chat_model` reads `AGENTS_LLM_MODEL` (`provider:model`). |

Tests use a scripted fake that implements the same protocol (`tests/fakes.py`).

### `agents/` — the reasoning agents

| File | What it does |
|---|---|
| `runner.py` | `AgentRunner.run`: builds context, resolves the system prompt (`_resolve_prompt`: `Platform.prompts` in a worker thread, local default on any failure, repository version for non-Langfuse text), discovers tools for a trusted `ToolExecutionContext`, calls the model with a timeout, retries transient errors with backoff and jitter, and returns an `AgentResult`. `trusted_context` is the one place identity and scope are set. Releases the gateway call budget after each attempt. |
| `result.py` | `AgentResult` envelope (status `success`/`partial`/`failed`, `trace_id`, timestamps, evidence ids, `prompt_name`, `prompt_version`, `prompt_source` and profile version) and `AgentFailure` (stable `FailureCode`, `retryable`, safe message). Failures are data, not exceptions. |
| `outputs.py` | What the model must return: `InvestigationOutput`/`FindingDraft`, `MasterPlanDraft`, `RcaDraft`, `RemedyDraft`. All frozen with `extra="forbid"`. They are proposals; code turns them into trusted records. |
| `prompts.py` | Trusted system prompts, `PROMPT_VERSION` and `DEFAULTS` (agent id to local default prompt, also the source for the Langfuse sync). Incident data never goes here; it goes in the `<untrusted_data>` block. Prompts are not the security boundary. |
| `master.py` | `MasterAgent.plan` asks the model for a plan, `validate_plan` checks it (registered investigators only, no duplicates, at most 4 tasks, metrics and logs mandatory), and `default_plan` replaces a rejected or failed plan. Also `missing_tasks`, `required_categories`. |
| `investigators.py` | `InvestigatorAgent.run_task` serves Metrics, Logs and Infrastructure. It keeps only findings whose category matches the agent and whose evidence ids were returned by tools in that run, saves them via `MemoryService.save_finding`, and fails the task if none survive. |
| `rca.py` | `RcaAgent.analyse` rejects evidence that is neither from this run's tools nor from stored findings, builds the `RcaReport` (id, service, time set by code), and lets `validate_and_store_rca` decide. Confidence never promotes a report. |
| `remedy.py` | `RemedyAgent.propose` requires a validated RCA, takes `environment` from incident metadata (never the model), checks evidence refs, runs the action policy, then dry-runs `simulate_remediation` through the Gateway. It never applies anything. |

`contracts/plan.py` holds `InvestigationPlan`, `InvestigationTask`, `AgentTaskResult` and the agent-to-category map.

### `observability/` — Langfuse tracing

| File | What it does |
|---|---|
| `tracer.py` | `Tracer`/`SpanHandle` protocols. `NoopTracer` (default), `LangfuseTracer` (wraps `Langfuse.start_as_current_observation`, `propagate_attributes` for the session, `score_trace` for scores), `RecordingTracer` (in-memory, same sanitising, used by tests), `sanitize` (JSON-safe, redacted, 4000-character cap), `build_langfuse_client` (one client shared by tracing and prompt management; `tracing_enabled=False` for prompts only) and `build_tracer` (returns the no-op tracer when disabled or when the client cannot start). `span(..., prompt=...)` links a generation to a Langfuse prompt version; other span kinds ignore it. |
| `audit.py` | `TracingAuditService` wraps the real audit service. The inner service runs first and stays authoritative; then one `tool:<id>` span is emitted per audit event with identifiers, outcome, error code, duration and plan hash. Argument values and results are never sent. |

How it is wired: `build_platform` builds the tracer from settings (or takes `tracer=`), wraps the gateway's audit service only when tracing is on, and exposes `Platform.tracer`. `AgentRunner.run` opens an `agent:<id>` span around `_run`. `LangChainReasoningModel(chat, tracer)` opens an `llm_call` generation span per model call. `IncidentWorkflow` opens `incident_workflow.run|resume` (session = incident id), wraps every node in `node:<name>` and sets outcome scores. Everything nests through the ambient OpenTelemetry context, so parallel investigator branches keep the right parents.

Privacy and safety rules: content (prompts, model output, agent output) is off unless `tracing_capture_content`; metadata is ids, statuses, counts and codes; everything passes `redact_value` (and Langfuse's `mask` hook); keys that look sensitive are masked whole, which is why the audit decision key is `authz_decision`, not `authorization`; with capture off no tool arguments or results are sent (`tool:<id>` spans carry `argument_names`, outcome, code, duration and plan hash), with capture on redacted and capped tool-call arguments and tool results appear inside `llm_call` input and output; exceptions are recorded by type only; the approval `interrupt` is marked expected, not an error; every tracer call is wrapped so a Langfuse outage cannot change agent or workflow behaviour.

### `prompt_management/` — Langfuse-hosted prompts

| File | What it does |
|---|---|
| `types.py` | `ResolvedPrompt` (name, text, version, source `local`/`langfuse`/`fallback`, label, fallback reason, and the Langfuse prompt object used for generation linking), the `PromptProvider` protocol, `prompt_name(prefix, agent_id)` and `validate_prompt_text`. |
| `local.py` | `LocalPromptProvider`: returns the repository default. The default when `prompt_source=local`. |
| `langfuse_provider.py` | `LangfusePromptProvider.get(name, fallback)`: `get_prompt(name, label=..., type="text", cache_ttl_seconds=..., fallback=..., fetch_timeout_seconds=...)`, then `compile()` and validation. Any failure returns the local default with a reason code. |
| `sync.py` | `sync_prompts(client, defaults, label="staging", apply=False)`: compares each default with Langfuse's latest version and creates a new unpromoted version where it differs. Refuses the `production` label and never overwrites. Unexpected errors propagate rather than being treated as "missing". |
| `cli.py`, `__main__.py` | `python -m prompt_management [--label L] [--apply]`: dry run by default. |

How it is wired: `build_platform` creates one shared Langfuse client (`observability.build_langfuse_client`, tracing off if only prompts are enabled) and builds the provider from settings, or takes `prompt_provider=`. It is exposed as `Platform.prompts`. `AgentRunner._resolve_prompt` calls it in a worker thread, sends the text as the system prompt and passes the Langfuse prompt object as `prompt_ref` through `ReasoningModel.run` so `LangChainReasoningModel` can link each `llm_call` generation to the prompt version. Which version runs is a Langfuse label decision (`production` by default); nothing in this project promotes a prompt.

Rules: a remote prompt must keep the `<untrusted_data>` rule, stay under 20000 characters and be text; otherwise the local default runs. Remote prompts are trusted instructions, so Langfuse write access should be restricted. The prompt text is never logged or traced by this layer.

### `executor/` and `verification/` — never given to an LLM

| File | What it does |
|---|---|
| `executor/executor.py` | `RemediationExecutor.execute` calls `apply_approved_remediation` as `remediation_executor` with the `approval_id` in the trusted context. `ActionGate` re-checks policy, sandbox and approval. Returns `completed` or `rejected`. |
| `verification/recovery.py` | `RecoveryVerifier.verify`: checks simulator state reflects the plan, then projects pool utilization as peak `db_active_connections` divided by the new `pool_max_connections` and compares it with `recovery_max_pool_utilization_percent` (default 70). Other actions have no model and fail closed. This is a simulation, not a live probe. |

### `workflow/` — LangGraph

| File | What it does |
|---|---|
| `state.py` | `IncidentWorkflowState` (ids, statuses, small dicts; `task_results` and `errors` use list reducers) and `IncidentStatus` (plain string constants so checkpoints hold JSON-safe values). |
| `evaluation.py` | `EvaluationSink` protocol, evaluation stage names, `stage_for_node` and `emit_stage` (5 s timeout, never raises). The only thing the workflow knows about evaluation; the implementation is in `../incident-agents-eval/`. |
| `graph.py` | `IncidentWorkflow`: builds and compiles the graph; `run(payload)` (the thread is the incident id; invalid ids are refused and a redelivered incident returns its existing state) and `resume(thread_id, approved, approved_by, plan_hash)` (the hash must echo the one shown in the interrupt). `WorkflowDeps` bundles the platform, model, approval issuer, clock and an optional `evaluation_sink`; `_traced` and `run`/`resume` call `emit_stage` after nodes and at the end of a run. `ApprovalIssuer` is the protocol the human-approval layer implements. |

### `intake/` — Kafka signals to workflow runs

Turns events that incident-ingestion's outbox relay publishes to `incident.signals` into workflow runs. Nothing else imports it.

| File | What it does |
|---|---|
| `signals.py` | `SignalMapper.map(raw)` parses the envelope (`schema_version` 1, `event_id`, `event_type`, `signal_id`, `payload`) as plain JSON and builds the payload the workflow's input guardrail validates. Raises `SignalSkipped` for events that need no run (other event types, `resolved` status) and `SignalRejected(code)` for ones that cannot run (`malformed_envelope`, `unsupported_schema_version`, `invalid_payload`, `invalid_incident_id`, `no_telemetry`). `ALERT_SCENARIOS` maps an alert name (`DbConnectionPoolExhausted`, `RedisMemoryExhausted`) to a simulator `sample-output` scenario. The investigation window comes from that scenario's `manifest.json` timeline, and `ground_truth.json` is never read. Priority comes from the canonical `priority`, else from `severity`, else `P3`. A service that is not in the topology falls back to the scenario's default service (`payment-service`). |
| `processor.py` | `SignalProcessor.process(raw)`: map, drop a repeated `event_id` (bounded in-memory set, remembered only after the run), register the incident's telemetry directory on `TelemetryCatalog`, then call `workflow.run`. Returns a `SignalOutcome`: `completed`, `awaiting_approval`, `escalated`, `duplicate`, `skipped` or `rejected`. It never approves: a run at the approval interrupt stays pending and its plan hash is logged. |
| `kafka_source.py` | The only module that imports `kafka`. `build_consumer(settings)` makes a `KafkaConsumer` with manual commits, `max_poll_records=1` and a raised `max_poll_interval_ms`, because a run calls an LLM. `consume(consumer, processor)` polls in a worker thread, processes one record, then commits. If handling raises, the error is logged and the offset is still committed so one bad event cannot block its partition. |

`scripts/consume_signals.py` wires it: settings, `build_platform` with no scenarios registered up front, the workflow, a `SignalMapper`, a `SignalProcessor` and the consume loop. Ctrl+C stops it after the current message.

### Top-level files

| File | What it does |
|---|---|
| `config.py` | `PlatformSettings`, validated, read from `AGENTS_<FIELD>` variables. The only place that reads the environment. Agent-layer fields: `llm_model`, `agent_run_timeout_seconds`, `max_agent_steps`, `max_agent_attempts`, `max_investigation_rounds`, `max_remedy_attempts`, `recovery_max_pool_utilization_percent`, `tracing_enabled`, `tracing_capture_content`, `tracing_environment`, `evaluation_enabled`, `prompt_source` (`local`/`langfuse`), `prompt_label` (not `latest`), `approval_wait_seconds`, `prompt_cache_ttl_seconds`, `prompt_fetch_timeout_seconds`, `prompt_name_prefix`. Intake fields: `kafka_bootstrap_servers`, `signals_topic`, `consumer_group`. |
| `bootstrap.py` | `build_platform(...)` creates and connects every component and returns a `Platform` (which also exposes `metrics`, for the verifier only, `telemetry`, the catalog that intake registers each ingested incident in, `action_policy`, `tracer` and `prompts`). Optional arguments `tracer=`, `prompt_provider=` and `prompt_version=` override what settings would build. The approval service is passed in and is deliberately not part of `Platform`. `seed_runbooks` loads runbooks. |

## How things flow

### 1. Startup

1. The application builds `PlatformSettings` (`config.py`) and an `InMemoryApprovalService` (owned by the human-approval layer).
2. `build_platform` loads the topology into `ServiceInventory`, creates the stores and adapters, and calls `build_registry`. That registers 17 tools, runs `validate_registry` and freezes the registry.
3. It builds the `ToolGateway`, `ToolDiscoveryService` and `ContextBuilder`, checking that every context profile uses retrieval types that exist.

### 2. A new incident

`IncidentInputGuardrail.validate` checks the payload. The caller then stores the result with `active.put_metadata`. Duplicates are detected because the metadata already exists.

A signal from Kafka reaches this step through `intake/`: ingestion writes the incident and an outbox event in one transaction, the outbox relay publishes it to `incident.signals`, and `consume_signals.py` hands each message to `SignalProcessor`, which maps it to the same payload and calls `workflow.run`.

```
incident.signals ─► consume (1 record, commit after) ─► SignalMapper ─► dedupe event_id
   ─► TelemetryCatalog.register(incident_id, scenario dir) ─► IncidentWorkflow.run ─► (approval interrupt: left pending)
```

### 3. Before an agent runs: building context

`ContextBuilder.build_context(agent_id, incident_id, task)`:

1. Reject an empty or over-long task. Look up the agent's profile. Load incident metadata (if active memory is down, fail with a coded error).
2. Run every retrieval in the profile in parallel, each with its own timeout. A failed source returns "unavailable" instead of an empty list.
3. Rank, then compress to the token budget (must-keep items first).
4. Assemble into `AgentContext`, with secrets redacted and the failed sources listed in `unavailable_sources`.
5. The node calls `render_context_for_agent` to produce the prompt text.

### 4. During an agent run: one tool call

`GatewayTool.ainvoke(arguments)` calls `ToolGateway.execute(tool_id, arguments, context)`:

1. **Budget.** Count the call against `max_tool_calls_per_execution` (before lookup, so floods of unknown tools also count).
2. **Lookup.** Unknown tool: structured error.
3. **Authorize.** Agent, environment, enabled and not blocked. Mutating tools also need an approval id.
4. **Bind scope and validate.** `incident_id` and `environment` must equal the trusted context or the call fails with `scope_violation`; if omitted they are filled in. Then the Pydantic input model validates. Unknown fields such as `agent_id` are rejected.
5. **Query limits.** Window, result limit and (for query tools) forbidden patterns.
6. **If the tool mutates infrastructure:** `ActionGate` checks policy, sandbox and approval, then the gateway writes an `attempted` audit event. If that write fails, nothing runs.
7. **Run the handler** under the tool's timeout.
8. **Check the output.** Right type, redacted, injection flagged, size capped, evidence extracted.
9. **Record evidence** in the ledger. Only ids that were stored are returned to the model.
10. **Audit** the outcome. Failures return a `ToolResult` with a code and safe message, never a stack trace.

### 5. Saving a finding

The model calls `save_agent_finding`. The handler reads the saving agent from the trusted context and calls `MemoryService.save_finding`, which redacts the text, builds a deterministic id, and asks `AgentOutputGuardrail` whether every evidence ref exists for this incident. Only then is the finding stored (status `validated`) and an event appended. A fabricated evidence id is rejected and nothing is stored.

### 6. RCA

The orchestrating code builds an `RcaReport` and calls `MemoryService.validate_and_store_rca`. The guardrail checks evidence, cited findings, required categories and contradictions. Only a valid RCA is marked `validated` and written to active memory.

### 7. Remediation

```
Remedy agent ──simulate_remediation──► gateway ──► policy + validated RCA + evidence refs
                                                    ──► sandbox (records passed plan hash)
Human approver ──InMemoryApprovalService.approve──► ApprovalRecord (id, plan hash, expiry)
Executor ─apply_approved_remediation (approval_id in trusted context)─► gateway
          ──► ActionGate: policy ✓ sandbox passed for this hash ✓ approval matches exact plan ✓ unused ✓
          ──► attempted audit ──► RemediationAdapter.apply (idempotent per plan hash) ──► status + event
```

A different target, parameter, environment or rollback plan changes the hash and invalidates the approval. Each approval works once.

### 8. Resolution

`ConsolidationService.consolidate` requires independent verification, a validated RCA and a remediation from the same incident. It writes the incident, validated findings, RCA, remediation outcome and a knowledge record in one atomic operation, then refreshes the active TTL. Running it twice produces the same durable records.

## The agent layer: how a workflow run flows

`IncidentWorkflow.run(payload)` drives these nodes. Routing is code, not LLM output.

```
validate_incident ─► master_plan ─► investigate (one Send per task, parallel)
                                         │
                                  validate_findings ──► (missing tasks, rounds left) ─► investigate again
                                         │ (mandatory categories covered)
                                         ▼
                                     rca_agent ◄─┐ rejected: retry with validator feedback
                                         │ validated   (bounded by max_investigation_rounds)
                                         ▼
                                   remedy_agent ◄─┐ rejected / sandbox failed: retry (bounded)
                                         │ ready
                                         ▼
                          approval_request ─► approval  (interrupt: waits for a human, with a deadline)
                                         │ approved
                                         ▼
                              executor ─► recovery_verify ─► memory_consolidation ─► END
        any gate failure or exhausted retry ─► escalate ─► END
```

1. **validate_incident.** `IncidentInputGuardrail` then `put_metadata`. A duplicate id is treated as a resume of the same incident; any other rejection escalates before an agent runs.
2. **master_plan.** The model proposes, `validate_plan` decides, `default_plan` is the fallback. The source (`llm` or `fallback`) is kept in state and an event is written.
3. **investigate.** Runs once per planned task, in parallel. Each result goes into `task_results` (a reducer-backed key; parallel branches must not write the same plain key).
4. **validate_findings.** Tasks without a completed result are re-dispatched while rounds remain. After the limit, the run goes on to RCA only if metrics and logs are both covered; otherwise it escalates.
5. **rca_agent.** Retried with the guardrail's issue codes as trusted feedback, then escalated.
6. **remedy_agent.** Retried with failure reasons, except `rca_not_validated`, which escalates immediately.
7. **approval_request, approval.** `approval_request` recomputes the plan hash against the sandbox-validated one and stores a deadline in state (`approval_wait_seconds`); it is a separate node because a paused node re-runs from its start on resume. `approval` calls `interrupt(...)` with the exact plan, hash and deadline. On resume the decision is refused if the approver is empty, the `plan_hash` differs from the one shown, or the deadline passed; otherwise the injected approval service issues the `ApprovalRecord` (refusing agent identities). Remedy always routes here: there is no unapproved path to the executor.
8. **executor.** Applies only through the Gateway with the approval id. A missing, mismatched, expired or reused approval is rejected and nothing changes.
9. **recovery_verify.** A failed check ends in `RECOVERY_FAILED` and escalation. The incident is never marked resolved.
Failure handling common to every node: a memory-store outage sets `halted` and every router then escalates (investigator branches record a failed task instead); provider errors are classified in `LangChainReasoningModel` (transient: retried; others: non-retryable `provider_error`) and anything unexpected in `AgentRunner` becomes a failed `AgentResult`, so no raw provider exception reaches the graph; tool results are escaped and wrapped in `<untrusted_data>` before the model sees them.

10. **memory_consolidation.** Builds the `RemediationRecord` and calls `ConsolidationService.consolidate(independently_verified=True)`.

## How the modules interact (quick reference)

| If you change... | It affects... |
|---|---|
| A contract in `contracts/` | Everything that stores or validates it. Bump `schema_version` for persisted shapes. |
| `compute_plan_hash` | Approvals, the sandbox ledger and the action gate. |
| A guardrail in `guardrails/` | The gateway (input, query, output, action), `MemoryService` (agent output) and the context assembler (redaction). |
| A store implementation | Nothing else, as long as it satisfies `memory/protocols.py`. |
| A tool's metadata | Discovery and authorization. `validate_registry` rejects inconsistent changes at startup. |
| A context profile | Only what that agent sees. It never changes what the agent is allowed to do. |
| An output model in `agents/outputs.py` | The matching agent's validation code and its prompt, and the fake handlers in `tests/fakes.py`. |
| A prompt in `agents/prompts.py` | Bump `PROMPT_VERSION` and add the agent to `DEFAULTS` (tests check every default passes `validate_prompt_text`). `ScriptedModel` keys its handlers by prompt text, so update the fakes too. Run `python -m prompt_management` to see the Langfuse drift. |
| A graph node or route in `workflow/graph.py` | The lifecycle statuses and the workflow tests. Keep route names equal to node names. |
| A span, score or metadata key | `tests/unit/observability`. Keep metadata structural; never put payload text or secrets in it. |
| The ingestion event envelope or `CanonicalIncident` fields | `intake/signals.py` (it parses them as plain JSON, so no import catches the change) and `tests/unit/intake`. |
| `ALERT_SCENARIOS` | Which alerts can be investigated; any other alert name is rejected as `no_telemetry`. |
| A limit in `config.py` | Retries, rounds and timeouts; tests that assert attempt counts read these from `platform.settings`. |

## Adding things

- **A tool:** add input and output models and a handler in the matching `tools/*_tools.py`, using `tool_metadata(...)` with an explicit agent list. Add gateway tests for an unauthorized agent, invalid arguments and (for telemetry) injection text.
- **An agent context profile:** add it to `DEFAULT_PROFILES`. Every retrieval type must exist in the two retrievers.
- **An agent:** add its output model, prompt and a class in `agents/` that uses `AgentRunner` with an `AgentSpec` (agent id, prompt, tool categories). Add a context profile and tool permissions, validate its output in code, then add a graph node and route. Test with `ScriptedModel`.
- **Run from Kafka:** start the infrastructure and ingestion's outbox relay, then `python scripts/consume_signals.py` with `AGENTS_LLM_MODEL` set. To support another alert, add it to `ALERT_SCENARIOS` with a simulator scenario that has `sample-output` telemetry.
- **A real model:** build it with `build_chat_model(settings.llm_model)`, wrap it in `LangChainReasoningModel(chat, platform.tracer)` and pass it as `WorkflowDeps.model`.
- **Langfuse prompts on:** set `AGENTS_PROMPT_SOURCE=langfuse` and the SDK's `LANGFUSE_*` variables, run `python -m prompt_management --apply` once to create `staging` versions, then promote the ones you want to the `production` label in Langfuse (or set `AGENTS_PROMPT_LABEL`).
- **Tracing on:** set `AGENTS_TRACING_ENABLED=true` and the Langfuse SDK's `LANGFUSE_*` variables; call `platform.tracer.flush()` before a short-lived process exits.
- **A real store:** implement the matching `Protocol` in `memory/protocols.py`, then replace the in-memory class in `bootstrap.build_platform` (it creates the stores itself today; only the approval service is passed in) and run the existing tests against it. Active memory is the worked example: `bootstrap.build_active_memory` picks the implementation from settings, and the contract tests are parametrized over both.

### Redis active memory

`RedisActiveMemory` (`memory/redis_active_memory.py`) implements `ActiveMemoryStore` over a Redis master found through Sentinel.

- **Selection and config.** `AGENTS_ACTIVE_MEMORY_BACKEND=redis` makes `bootstrap.build_active_memory` call `RedisActiveMemory.from_sentinel(...)` with the `AGENTS_REDIS_*` settings (`config.py`: sentinels, master name, passwords as `SecretStr`, socket timeout, pool size, address map). Construction does no network I/O. `Platform.aclose()` closes the pool, and the two scripts call it on exit.
- **Same keys, TTL and limits as the in-memory store** (`keys.py`, `MAX_EVENTS`, `MAX_FINDINGS`). Metadata, sections and RCA are strings written with `SET ... EX`. Findings are a hash, summaries a hash of `{version, text}`, events a capped stream plus a `...:events:seq` counter. Every key is written with a TTL.
- **Atomicity through Lua.** Three small scripts keep concurrent workers from interleaving: finding insert with the cap, the summary compare-and-set (`VersionConflictError` on a stale version), and event append (the sequence number is assigned inside the script so it matches stream order).
- **Failures are outages, not empty results.** Any Redis, socket or timeout error becomes `MemoryUnavailableError` carrying only the exception type (the original message can hold a host or password). The context builder, tools and workflow already treat that as "unavailable", so an outage escalates the incident and never reads as "no data".
- **Failover.** All reads and writes go to the Sentinel-elected master (a replica could lag and break the compare-and-set). A command that races a failover raises `MemoryUnavailableError`, and the next call discovers the new master. `_MappedSentinel` can rewrite the advertised master host (`AGENTS_REDIS_ADDRESS_MAP`), needed when Sentinel advertises a name the client cannot resolve, as with the compose setup on some hosts.
- **Scope.** Redis is working state only. Durable records, audit and approvals belong in PostgreSQL (rules in `.claude/rules/python-standards.md` §12).

## Tests

`pytest` runs everything from this folder with no network, Redis server, PostgreSQL or LLM (Redis is `fakeredis`; the live Sentinel test in `tests/integration/test_redis_sentinel_live.py` is skipped unless `AGENTS_TEST_REDIS_SENTINELS` is set). `tests/unit/memory/test_redis_active_memory.py` runs one contract suite against both active stores, so the two cannot drift apart. Fixtures in `tests/conftest.py` build a full `Platform` over the simulator's `db-pool-exhaustion` sample output with a fake clock. `tests/integration/test_inc_1001_e2e.py` walks the whole incident (investigation, RCA, approval, remediation, consolidation). `tests/unit/test_review_regressions.py` pins the fixes from the code reviews.

Review-fix regression tests (`tests/unit/workflow/test_review_fixes.py`) cover partial evidence with a failed infrastructure task, store outages, approval binding/approver/deadline, one run per incident, provider-error classification and secret hygiene, tool-result escaping, the executor's malformed-result guard and the prompt-label guards. Prompt-management tests (`tests/unit/prompts/test_prompt_management.py`) cover validation, the Langfuse provider's arguments and every fallback path, the runner using remote versus local text, prompt metadata on spans, generation linking, platform wiring and the sync command's governance (dry run, `staging` only, no `production`, no overwrite). Tracing tests (`tests/unit/observability/test_tracing.py`) cover the span tree and parents, session and scores, the interrupt not being an error, content off by default, redaction and the size cap, the Langfuse adapter against a fake client, a broken client not breaking the workflow, audit fail-closed behaviour, and generation spans. Intake tests (`tests/unit/intake/test_intake.py`) cover envelope mapping, the service and priority fallbacks, skipped and rejected events never reaching the workflow, a redelivered `event_id` running once, escalation and pending-approval outcomes, the real workflow reaching the approval gate from an ingested event with nothing applied, and the consume loop committing every message even when handling fails. This test directory has no `__init__.py`, like the other test directories, so it does not shadow the `intake` package. Agent-layer tests: `tests/fakes.py` has `ScriptedModel` (runs real tool calls through the Gateway, records evidence like the real loop) and `happy_handlers` for INC-1001. `tests/unit/agents/test_agents.py` covers the LangChain tool loop (using a fake chat model), the runner's retry, timeout and fail-closed behaviour, plan validation, the executor and the verifier. `tests/unit/workflow/test_workflow.py` runs the whole graph: the full INC-1001 path with approval, rejected and expired approvals, an agent identity as approver, a fallback plan, fabricated evidence, an ungrounded RCA, blocked, unknown and out-of-range actions, a fix too small to verify, and an invalid incident.

## Not built yet

- A run with a real LLM, prompts are untested against a real model. Evaluation exists in `../incident-agents-eval/` (see its CODE_GUIDE) but has not been run against a real model either.
- A PostgreSQL store (durable knowledge, audit, approvals); the other stores, the approval service and the workflow checkpointer are in-memory. Redis exists for active memory only.
- A live Langfuse run (tracing and prompts are only tested against fakes or the credential-less SDK), prompt variables and chat prompts, one trace across the approval pause, a traces tool, an authenticated approval service, and per-execution concurrency limits.
- Kafka intake is built (`intake/`), but it has only run against a fake consumer. It has no real broker test and does not retry a failed message. Its dedupe set is in memory, so after a restart only the workflow's one-run-per-incident check protects against a redelivery. Ingested alerts are investigated against simulator sample data chosen by alert name, not live telemetry. A run paused for approval can only be resumed by code that calls `workflow.resume`, because there is no approval API.
- Master does not save an orchestration summary; Remedy cannot call `save_remediation_plan` or `request_human_approval` as tools (the workflow does those steps).
- Verification only models the pool-size config change; restart and scale actions fail closed.
- Ruff, a type checker and the specialist code reviews have not been run on the agent layer.

See "Known gaps" in [CLAUDE.md](CLAUDE.md).
