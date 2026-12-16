---
paths:
  - "incident-agents/**/*.py"
  - "incident-agents/tests/**/*.py"
---

# Orchestration Rules

The orchestrator coordinates the agents. It consumes incident signals, runs the agent workflow for each incident, gates remediation behind approval, and records the outcome. Single-agent behavior is in [agents.md](agents.md), security in [security.md](security.md), general Python in [python-standards.md](python-standards.md). The deterministic platform layer (guardrails, Tool Gateway, memory, context engine) exists under `incident-agents/`. The orchestrator and the LangGraph graph do not exist yet, so these rules shape them.

## 1. Role of the orchestrator

- The orchestrator owns workflow control: which agent runs next, with which inputs, under which limits. Agents never decide routing, call each other, or share state outside the orchestrator.
- The orchestrator holds no domain reasoning. Analysis stays in agents. Routing is separate from business logic (python-standards.md §13).
- The workflow is a typed graph (LangGraph or equivalent) with an explicit state schema. Every node, edge and routing condition is declared in code, not decided by free-text model output.
- Keep one workflow definition per purpose (e.g. investigate, propose remediation). Don't build a generic "agent that calls agents" loop.

## 2. Intake and idempotency

- The orchestrator consumes `incident.signals`. Delivery is at-least-once, so **dedupe on `event_id`** before starting work. A redelivered event must not start a second run.
- A workflow run is keyed by `incident_id`. At most one active run per incident. Concurrent events for an active incident are queued or merged, never run in parallel.
- Commit the consumer offset only after the event's outcome is durably recorded (run started, or event rejected and recorded). Never commit before.
- Validate each consumed event against the canonical schema, including `schema_version`. An invalid event is rejected and recorded as a structured failure. It never crashes the consumer or blocks the partition. Poison messages go to a dead-letter path after bounded retries.
- Ordering is guaranteed only per `signal_id` partition key. Don't assume cross-incident order.

## 3. Workflow state and context

- The state schema is a Pydantic model with `incident_id`, `trace_id`, `run_id`, `status`, step results, and budget counters. Nodes return explicit state updates. No in-place mutation of shared state.
- Each agent receives only the slice of state it needs (agents.md §1, Context). The orchestrator builds that input, so one agent's raw output is never passed blindly to another.
- Pass structured, validated results between agents, not prose. An agent's output is re-validated at the handoff. Treat it as untrusted if it embeds retrieved telemetry (security.md rule 3).
- State is persisted by a checkpointer so a run survives restart. PostgreSQL is the durable store. Redis is never the only copy of run state (python-standards.md §12).

## 4. Execution control

- Every run has an overall deadline, and every step has its own timeout inside it. Step retries and tool calls draw from the run's budget.
- Bound each run: max steps, max total tool calls, max tokens, max wall-clock time, max fan-out. Hitting a limit ends the run as `partial` or `failed`, never loops or truncates silently.
- Parallel agent steps use bounded concurrency. Fan-out joins have a defined timeout and a defined policy for missing branches (proceed `partial` or fail).
- No cycles without a bounded iteration count (e.g. RCA refinement loop has a max number of passes and a stop condition).
- Retry only transient step failures, with exponential backoff and jitter. Never replay a non-idempotent step. Use the step's idempotency key.

## 5. Failure handling

- A failed or partial agent result is data the orchestrator routes on. It doesn't raise through the graph.
- Define the policy per step: retry, skip and mark `partial`, fall back, or abort. Document it next to the step.
- A run always ends in a terminal status (`completed`, `partial`, `failed`, `cancelled`, `timed_out`) with a recorded reason. No run is left `running` after a crash. Recovery on restart resumes from the last checkpoint or marks the run failed.
- Failure responses are structured and carry no payload values or secrets (security.md rule 2).
- One incident's failure never stops processing of other incidents.

## 6. Approval gate and remediation

- The path from "remediation proposed" to "remediation executed" always crosses the approval gate. The gate is a separate step the orchestrator cannot skip, shortcut, or satisfy from model output (security.md rules 8–9).
- The orchestrator records the proposal, the approver, the decision and the approved action exactly as proposed. Execution is allowed only if the approved action matches the executed action. Any change requires a new approval.
- Waiting for approval is a durable paused state with an expiry, not a blocked thread. On expiry or rejection the run ends with a recorded outcome. Nothing executes.
- Execution runs only through the audited, approval-gated path. Every proposed, approved, rejected and executed action is audited, and execution fails if the audit write fails (security.md rule 10).
- Investigation steps can't be wired to remediation tools (agents.md §6). The orchestrator enforces capabilities per step.

## 7. Authorization and isolation

- Authorization is checked per `incident_id` at run start and carried through the run. Nothing in agent or telemetry content widens that scope (security.md rule 7).
- Runs for different incidents share no state, context, or cached results unless explicitly keyed by `incident_id`.

## 8. Observability

- Create one `trace_id` per run, propagated to every agent, tool call and event. All spans and logs include `trace_id`, `incident_id`, `run_id` and `agent_id`.
- Emit step events: started, succeeded, retried, failed, timed out, approval requested, approval decided. These must be enough to reconstruct what happened without reading prompts.
- Record per-run metrics: duration, step counts, retries, token usage, terminal status. Hook them into the project's observability stack.
- Log identifiers and outcomes, not payloads or full prompts (python-standards.md §10).

## 9. Output and downstream

- A completed run produces one structured, versioned result (findings with evidence, proposed remediations, status, limits hit, model and prompt versions). `eval/` and any API read this, not agent logs.
- Publishing results or events uses the transactional outbox pattern (state change and event in one transaction). The orchestrator doesn't publish to Kafka directly (ingestion RULES §8).
- Never include `ground_truth.json` in any run input or output (security.md rule 11).

## 10. Testing orchestration

- Tests use fake agents, a fake Tool Gateway, an in-memory checkpointer and an injected clock. No network and no live LLM.
- Cover: duplicate event delivery (no second run), concurrent events for one incident, restart mid-run and resume, step timeout, retry exhaustion, partial fan-out, budget limits, poison event, approval granted, rejected, expired and mismatched, and a failed audit write blocking execution.
- Test the graph's routing as a table of (state → next node) cases, without invoking agents.
