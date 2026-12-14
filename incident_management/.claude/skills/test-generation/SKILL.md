---
name: test-generation
description: Generate focused unit, integration, contract, security, evaluation, and end-to-end tests for project behavior and failure modes.
---

# Test generation workflow

## 1. Derive test cases
Read acceptance criteria, implementation, schemas, and existing tests. Build a matrix of:
- Happy path
- Invalid input
- Unauthorized access
- Boundary values
- Dependency failure and timeout
- Retry/idempotency
- Concurrency and partial failure
- Recovery/checkpoint/resume
- Audit and observability behavior

## 2. Choose the correct test layer
- Unit: pure logic and isolated components, mocked external boundaries.
- Integration: real isolated Redis/PostgreSQL or adapter semantics.
- Contract: API, event, agent, and tool schemas.
- Security: negative authorization, injection, replay, and isolation cases.
- Evaluation: curated examples for groundedness, evidence use, tool choice, and policy compliance.
- E2E: full simulated incident lifecycle.

## 3. Project-specific cases
- Metrics/logs/traces branches can complete in parallel and tolerate one branch failing.
- Investigation tools remain read-only.
- RCA references evidence IDs and distinguishes fact/hypothesis/unknown.
- Remediation requires approval before any state-changing adapter call.
- Approval is scoped, expires, and cannot be replayed.
- Tool Gateway rejects unknown tools, invalid schemas, and disallowed agent/tool combinations.
- LangGraph checkpoint recovery does not duplicate side effects.

## 4. Implement tests
Use pytest, Arrange/Act/Assert, descriptive names, small fixtures, deterministic clocks/LLM stubs, and explicit async timeouts. Avoid sleeps and real external production services.

## 5. Execute and report
Run focused tests first, then impacted suites. Report exact commands, results, skips, and remaining gaps. Never fabricate test results.
