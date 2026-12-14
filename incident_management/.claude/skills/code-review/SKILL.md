---
name: code-review
description: Perform a focused, evidence-based review of a code diff for correctness, maintainability, tests, security, and operational risks.
---

# Code review workflow

## 1. Establish scope
Inspect the diff, related implementation, repository rules, contracts, and tests. Do not review isolated lines without understanding their callers and consumers.

## 2. Review in this order
1. Correctness and acceptance criteria
2. Authorization, trust boundaries, input validation, and secret handling
3. Data integrity, concurrency, retries, idempotency, and failure handling
4. API/event/tool/state contract compatibility
5. Test coverage and test quality
6. Type safety, maintainability, and dependency direction
7. Performance and resource bounds
8. Logging, tracing, audit, and documentation

## 3. Project-specific checks
- No investigation agent has write-capable permissions.
- No model output directly authorizes a tool or remediation.
- All tools go through Tool Gateway validation and authorization.
- HITL approval is exact-action/parameter bound, expiring, one-time, and revalidated.
- Agent outputs are schema-validated and evidence-linked.
- Harness execution is bounded and isolated.
- Simulated adapters are not represented as real production integrations.

## 4. Findings
Report only actionable findings. Each finding must include severity, file/line, concrete scenario, impact, and a fix. Separate defects from suggestions.

## 5. Verdict
Choose APPROVE, APPROVE WITH FOLLOW-UPS, or BLOCK. List tests actually run and checks still required. Do not silently fix issues during a review; delegate fixes to the implementation owner.
