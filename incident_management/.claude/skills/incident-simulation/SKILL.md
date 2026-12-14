---
name: incident-simulation
description: Design or extend deterministic simulated production incidents with telemetry, topology, evidence, runbooks, expected RCA, and approval-gated remedy paths.
---

# Incident simulation workflow

## 1. Define the scenario
Document:
- Scenario ID and name
- Business/service impact
- Affected services and dependencies
- Trigger and timeline
- Expected symptoms
- Root cause and contributing factors
- Recovery objective
- Safe simulated remedy

## 2. Build a coherent simulated environment
Provide consistent synthetic:
- Service topology and dependency edges
- Prometheus-like metrics and alert events
- Elasticsearch-like structured logs
- Tempo-like trace spans and trace relationships
- Deployment/configuration events where relevant
- Runbook excerpts and known-good baselines

All timestamps, service names, request IDs, trace IDs, and incident IDs must correlate. Label the data as synthetic.

## 3. Define expected investigation evidence
For each telemetry source specify:
- Query/tool used
- Expected observation
- Evidence ID
- Timestamp/window
- Confidence and limitations

Do not make the RCA depend on a clue that the investigation tools cannot retrieve.

## 4. Define expected agent behavior
- Master agent decomposes investigation and coordinates bounded sub-tasks.
- Metrics/logs/traces agents gather evidence only.
- RCA analyst synthesizes evidence and identifies alternatives/unknowns.
- Remediation agent proposes a safe plan with risks, prerequisites, validation, and rollback.
- Human approval is required before simulated state-changing execution.

## 5. Add failure and adversarial variants
Include missing telemetry, noisy logs, misleading but benign symptoms, partial tool outage, timeout, duplicate event, prompt injection embedded in a log/runbook, and rejected/expired approval.

## 6. Acceptance criteria
A scenario is complete when the expected evidence is discoverable, the RCA is grounded, the remedy is safe and approval-gated, audit events are produced, and automated tests cover success and failure paths.
