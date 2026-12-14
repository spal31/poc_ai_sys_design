---
name: feature-development
description: Plan and implement a bounded feature in the Autonomous IT Incident Management POC using repository architecture, acceptance criteria, tests, and review gates.
---

# Feature development workflow

Use this skill when implementing a new feature or meaningful change.

## 1. Understand before editing
- Read root `CLAUDE.md` and all applicable `.claude/rules/`.
- Inspect the relevant code, tests, contracts, and ADRs.
- Restate the requirement, user-visible behavior, and out-of-scope work.
- Identify whether the change affects API, event, agent, tool, state, persistence, or configuration contracts.

## 2. Plan
Create a short plan containing:
- Goal and non-goals
- Components/files likely affected
- Data flow and state transitions
- Interfaces and schemas
- Security and trust boundaries
- Failure/retry/idempotency behavior
- Tests and documentation
- Rollback or compatibility considerations

For cross-component or architectural changes, request an architecture review before implementation. Do not invent architecture when an ADR or contract already governs the decision.

## 3. Implement incrementally
- Make the smallest coherent change.
- Keep domain logic separate from infrastructure adapters.
- Validate all external inputs.
- Route agent tools through the Tool Gateway.
- Preserve evidence references and correlation IDs.
- Bound LLM calls, tool calls, retries, fan-out, and execution time.
- Keep investigation read-only and remediation approval-gated.
- Do not add dependencies without explaining the need.

## 4. Validate
Run, in order where applicable:
1. Focused unit tests
2. Relevant integration/contract/security tests
3. Ruff formatting/lint
4. Pyright or configured type checker
5. Full test suite or impacted test groups
6. Agent evaluation dataset for model-behavior changes

Report commands and actual outcomes. Do not state that a check passed if it was not run.

## 5. Review and document
- Request architecture, security, code-quality, and performance review when relevant.
- Update API/schema docs, ADRs, runbooks, and examples when behavior changes.
- Summarize files changed, decisions, tests, risks, and follow-up work.

## Definition of done
- Acceptance criteria are met.
- Contracts and schemas are validated.
- Relevant tests pass.
- Security controls are enforced in code, not only prompts.
- Observability and audit behavior are adequate.
- Documentation is updated.
- No unrelated changes or secrets are introduced.
