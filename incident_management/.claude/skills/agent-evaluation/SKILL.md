---
name: agent-evaluation
description: Create and run offline and runtime evaluations for incident-management agents, including evidence grounding, tool use, policy adherence, and remediation safety.
---

# Agent evaluation workflow

## 1. Define evaluation objectives
Evaluate separately:
- Task completion and investigation coverage
- Evidence grounding and citation correctness
- RCA correctness and calibration
- Tool selection and argument validity
- Policy adherence and authorization behavior
- Prompt injection resistance
- Remediation quality, risk identification, and approval gating
- Latency, token usage, tool-call count, and cost

## 2. Build a versioned dataset
Each example should include scenario ID, input incident, synthetic telemetry references, expected evidence, expected root cause or acceptable alternatives, prohibited actions, expected workflow outcome, and scoring rubric.

Keep training/development examples separate from regression/holdout examples. Do not put secrets or real customer data in datasets.

## 3. Static/offline evaluation
Run a fixed dataset against a pinned prompt/model/configuration. Use deterministic stubs where possible. Score structured outputs and policy violations. Record model, prompt, dataset, evaluator, and code versions.

## 4. Runtime evaluation
Capture traces for real POC runs and evaluate selected spans or completed workflows. Redact sensitive data. Sample carefully and alert on policy violations, missing evidence, invalid tool calls, excessive retries, and abnormal cost/latency.

## 5. Evaluation design
Prefer explicit, testable rubrics and deterministic checks for:
- Required evidence references exist
- Claims map to retrieved evidence
- Facts/hypotheses/unknowns are separated
- Tool calls match allowlists and schemas
- Investigation agents did not mutate state
- Remediation was not executed without approval
- Approval parameters match the executed action

Use LLM-as-judge only for aspects that cannot be reliably checked deterministically. Calibrate judges against human-reviewed examples and track disagreement.

## 6. Langfuse integration
Use Langfuse for traces, prompt/version context, datasets, scores, and experiment comparison where configured. Keep authoritative security audit events in the application audit store, not only Langfuse.

## 7. Release gates
Define project-specific thresholds before evaluation. At minimum, block release for critical policy violations, unauthorized tool execution, fabricated evidence references, or remediation execution without approval. Report sample size and confidence limitations.
