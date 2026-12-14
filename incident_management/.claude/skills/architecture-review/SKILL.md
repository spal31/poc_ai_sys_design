---
name: architecture-review
description: Review a proposed or implemented design for component boundaries, contracts, data flow, reliability, security, and consistency with project ADRs.
---

# Architecture review workflow

## Inputs
Identify the requirement, proposal/diff, affected components, relevant ADRs, and constraints. If these are unavailable, state what is missing.

## Review
1. Map components and ownership.
2. Trace request/event flow from ingestion through orchestration, investigation, RCA, remediation proposal, approval, and audit.
3. Verify LangGraph owns workflow state and routing; DeepAgent does not bypass workflow policy.
4. Verify read-only investigation and evidence-grounded RCA.
5. Verify Tool Gateway is the only path to agent tools.
6. Verify the harness isolates execution and enforces resource and access limits.
7. Verify remediation is proposal-only until scoped human approval.
8. Review persistence, cache consistency, idempotency, retries, timeouts, and recovery.
9. Review API/event/tool schemas and compatibility.
10. Review observability, auditability, tests, and documentation.

## Output
- Verdict: APPROVE / APPROVE WITH FOLLOW-UPS / BLOCK
- Component ownership and data-flow summary
- Findings with severity, location, evidence, impact, and recommendation
- Contract and migration impact
- Failure-mode gaps
- Required tests and documentation
- ADRs to create or update

## Guardrails
Do not introduce a new framework or service without a demonstrated need. Do not treat prompt instructions as enforcement. Do not assume real infrastructure exists; the current POC uses simulated incidents and telemetry.
