# incident-agents: code guide

This guide explains every package in `incident-agents/` (tests excluded), how a request flows through it, and how the modules depend on each other. For commands, settings and the rules the code enforces see [CLAUDE.md](CLAUDE.md). For agent rules see [../.claude/rules/agents.md](../.claude/rules/agents.md).

**What exists today.** This folder holds the deterministic *platform layer* that future LLM agents run on: guardrails, a tool gateway with tools, active and durable memory, and a context builder. The LangGraph graph and the LLM calls do not exist yet. Stores, the sandbox and the remediation "executor" are in-process simulations behind interfaces, so real Redis and PostgreSQL implementations can replace them.

**The core idea.** The LLM only *requests* things. Deterministic code decides what is allowed, what context the model sees and what gets stored. Nothing the model writes can change its own identity, scope or permissions.

## The big picture

```
                        (future) LangGraph nodes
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
   Active (Redis-style)       topology, runbooks, simulated remediation state
   Durable (Postgres-style)
   Evidence ledger
```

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
                                                     
config ──► bootstrap ──► (wires everything; imports all packages)
```

| Package | Imports from | Never imports |
|---|---|---|
| `contracts` | nothing in this project | everything else |
| `guardrails` | `contracts` | `memory`, `tool_platform`, `context_engine` |
| `memory` | `contracts`, `guardrails` | `tool_platform`, `context_engine` |
| `context_engine` | `contracts`, `guardrails`, `memory` | `tool_platform` |
| `tool_platform` | `contracts`, `guardrails`, `memory` | `context_engine` |
| `bootstrap` | all packages and `config` | n/a (it is the composition root) |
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
| Active memory (`ActiveMemoryStore`) | Short-term, per-incident working state: metadata, findings, summaries, events, RCA, sections. Every key has a TTL. | `InMemoryActiveMemory`, which mirrors the Redis key design in `keys.py`. |
| Durable knowledge (`DurableKnowledgeStore`) | Long-term validated history: incidents, RCA, knowledge, remediation outcomes, runbooks. | `InMemoryDurableKnowledge`, with validated-only search and atomic upserts like PostgreSQL. |
| Evidence ledger (`EvidenceStore`) | Which evidence ids tools actually returned for each incident. | `InMemoryEvidenceLedger`, bounded, first write wins. |

| File | What it does |
|---|---|
| `protocols.py` | The three store interfaces. |
| `schemas.py` | Stored models: `VersionedText`, `IncidentEvent`, `RunbookRecord`, `KnowledgeRecord`, `RemediationRecord`, `ConsolidationBundle`. |
| `keys.py` | Redis key builders and the allowlist of section names. |
| `active_memory.py` | The active store: TTL emulation with an injected clock, versioned summaries (optimistic concurrency), idempotent finding writes, capped events and findings. |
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

### Top-level files

| File | What it does |
|---|---|
| `config.py` | `PlatformSettings`, validated, read from `AGENTS_<FIELD>` variables. The only place that reads the environment. |
| `bootstrap.py` | `build_platform(...)` creates and connects every component and returns a `Platform`. The approval service is passed in and is deliberately not part of `Platform`. `seed_runbooks` loads runbooks. |

## How things flow

### 1. Startup

1. The application builds `PlatformSettings` (`config.py`) and an `InMemoryApprovalService` (owned by the human-approval layer).
2. `build_platform` loads the topology into `ServiceInventory`, creates the stores and adapters, and calls `build_registry`. That registers 13 tools, runs `validate_registry` and freezes the registry.
3. It builds the `ToolGateway`, `ToolDiscoveryService` and `ContextBuilder`, checking that every context profile uses retrieval types that exist.

### 2. A new incident

`IncidentInputGuardrail.validate` checks the payload. The caller then stores the result with `active.put_metadata`. Duplicates are detected because the metadata already exists.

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

## How the modules interact (quick reference)

| If you change... | It affects... |
|---|---|
| A contract in `contracts/` | Everything that stores or validates it. Bump `schema_version` for persisted shapes. |
| `compute_plan_hash` | Approvals, the sandbox ledger and the action gate. |
| A guardrail in `guardrails/` | The gateway (input, query, output, action), `MemoryService` (agent output) and the context assembler (redaction). |
| A store implementation | Nothing else, as long as it satisfies `memory/protocols.py`. |
| A tool's metadata | Discovery and authorization. `validate_registry` rejects inconsistent changes at startup. |
| A context profile | Only what that agent sees. It never changes what the agent is allowed to do. |

## Adding things

- **A tool:** add input and output models and a handler in the matching `tools/*_tools.py`, using `tool_metadata(...)` with an explicit agent list. Add gateway tests for an unauthorized agent, invalid arguments and (for telemetry) injection text.
- **An agent context profile:** add it to `DEFAULT_PROFILES`. Every retrieval type must exist in the two retrievers.
- **A real store:** implement the matching `Protocol` in `memory/protocols.py`, then replace the in-memory class in `bootstrap.build_platform` (it creates the stores itself today; only the approval service is passed in) and run the existing tests against it.

## Tests

`pytest` runs everything from this folder with no network, Redis, PostgreSQL or LLM. Fixtures in `tests/conftest.py` build a full `Platform` over the simulator's `db-pool-exhaustion` sample output with a fake clock. `tests/integration/test_inc_1001_e2e.py` walks the whole incident (investigation, RCA, approval, remediation, consolidation). `tests/unit/test_review_regressions.py` pins the fixes from the code reviews.

## Not built yet

The LangGraph graph and agent prompts, real Redis and PostgreSQL stores, a traces tool, tracing (Langfuse or OpenTelemetry), an authenticated approval service, and per-execution concurrency limits. See "Known gaps" in [CLAUDE.md](CLAUDE.md).
