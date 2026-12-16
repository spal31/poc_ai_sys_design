# CLAUDE.md — incident-agents

This file provides guidance to Claude Code (claude.ai/code) when working in `incident_management/incident-agents/`. Project-wide conventions are in [../CLAUDE.md](../CLAUDE.md). Agent rules are in [../.claude/rules/agents.md](../.claude/rules/agents.md).

## Purpose

LLM-powered agents that perform root cause analysis and propose remediations (config diffs, runbook steps). Inputs come from `../incident-simulator/`: telemetry in `sample-output/<scenario>/` (`metrics.json`, `logs.ndjson`) and context in `topology/services.yaml`, `runbooks/`. **Never** read or pass `ground_truth.json`: the telemetry catalog only ever opens `metrics.json` and `logs.ndjson`.

## Status

Implemented: the deterministic **platform layer** the agents run on (guardrails, tool platform, memory, context engine). Not implemented yet: the LangGraph graph, the agent prompts/LLM calls, the Redis and PostgreSQL+pgvector store implementations, the traces tool (the simulator has no traces), and the Kafka consumer of `incident.signals`. The design is the guardrails/tools/context/memory HLD+LLD document (`incident_management_guardrails_tools_context_memory_hld_lld.md`), which is not yet committed to this repo; it should be added under `docs/`.

**Everything here is POC simulation**: the stores, the lexical similarity, the simulator-backed adapters, the sandbox and the remediation "executor" are simulated, not production integrations. All stores are in-memory implementations of `Protocol`s (`memory/protocols.py`). They mirror the Redis key design and TTLs and PostgreSQL's validated-only search and atomic upsert, so real stores can be swapped in without touching callers. Lexical similarity (`memory/similarity.py`) stands in for pgvector distance.

## Commands

Run from this folder (Python 3.13 locally, 3.14 target):

```
python -m pip install -r requirements-dev.txt
python -m pytest -v
```

Tests need no network, Redis, PostgreSQL or LLM. Ruff and a type checker are not configured in the repo yet, so none have been run here.

`config.py` is the only module that reads the environment. Each `PlatformSettings` field maps to `AGENTS_<FIELD>`: `ENVIRONMENT`, `SIMULATOR_ROOT` (default: the sibling `../incident-simulator`), `MAX_TOOL_CALLS_PER_EXECUTION`, `MAX_TOOL_OUTPUT_CHARS`, `MAX_INCIDENT_PAYLOAD_BYTES`, `MAX_INVESTIGATION_WINDOW_HOURS`, `ACTIVE_INCIDENT_TTL_SECONDS`, `AGENT_SCRATCHPAD_TTL_SECONDS`, `APPROVAL_TTL_SECONDS`, `DEPENDENCY_TIMEOUT_SECONDS`, `MODEL_WINDOW_TOKENS`, `INSTRUCTION_RESERVE_TOKENS`, `OUTPUT_RESERVE_TOKENS`. Invalid values fail at startup with a pydantic `ValidationError`. No secrets are read. `pytest.ini` and `conftest.py` put this folder on the path, so no `PYTHONPATH` is needed. `bootstrap.build_platform()` is the composition root.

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
| `memory/` | Active store (Redis-style), durable store (Postgres-style), evidence ledger, `MemoryService`, `ConsolidationService`, runbook loader |
| `context_engine/` | Profiles, providers, ranker, compressor, token budget, assembler, `ContextBuilder`, prompt rendering |

## Registered tools (13, simulator-backed)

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
| memory (write) | `save_agent_finding` | investigators, RCA |
| memory (write) | `save_agent_summary` | all reasoning agents |
| remediation | `simulate_remediation` | remedy |
| remediation | `apply_approved_remediation` | executor only |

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

`incident:{id}:metadata|summary|findings|events|rca`, `incident:{id}:{context|baseline|simulator_state|remediation_status|agent_status}` (the allowlisted sections in `memory/keys.py`), `agent:{agent}:session:{id}`. Every key has a TTL: 7 days for incident keys (refreshed on write and on resolution), 1 hour for the agent scratchpad (refreshed on write). Events are capped at 1000 and findings at 500 per incident.

## Adding a tool

Add an input model (extends `ToolInput`) and output model (extends `ToolOutput`), register the handler in the matching `tools/*_tools.py` with `tool_metadata(...)`, and list the allowed agents explicitly. Add gateway tests for unauthorized agents, invalid arguments and (for telemetry) prompt-injection text. `validate_registry` runs at startup and rejects inconsistent metadata.

## Known gaps

Not yet implemented against [../.claude/rules/agents.md](../.claude/rules/agents.md): the `AgentResult`/failure envelope, per-run deadlines and retries, a `trace_id` (use `correlation_id` until one is chosen), and the fake-LLM test approach. `schema_version` exists on finding, RCA, proposal and approval contracts only.

- Redis and PostgreSQL/pgvector store implementations (the Protocols are ready).
- Traces tool and traces investigator evidence.
- Rate-limit counters, the audit log (ring buffer of 10k events), the evidence ledger (1000 incidents, LRU) and the parsed-file cache (8 files, LRU) are bounded but in-process. Durable audit and approvals belong in PostgreSQL, not Redis, before real use.
- `InMemoryApprovalService` only rejects agent identities as approvers; a real approval service must authenticate a human approver. `ToolExecutionContext` is trusted by construction: nothing signs it, and the gateway does not yet compare `context.environment` with the incident's own environment or check `user_identity`.
- Per-tool call concurrency and shared fan-out limits across concurrent `build_context` calls are not enforced yet; add semaphores when real stores land.
- The call budget is spent before authorization, so denied probes consume it.
- Blocking file parsing runs in a worker thread (`ParsedFileCache`), but files over 100 MB are refused rather than streamed.
- Token counts are a four-characters-per-token estimate.
- Langfuse/OpenTelemetry tracing is not wired in. The audit events carry `correlation_id` and `execution_id` for that.
