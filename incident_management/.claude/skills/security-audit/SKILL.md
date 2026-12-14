---
name: security-audit
description: Perform a threat-oriented security audit of APIs, agents, prompts, tools, harness execution, approvals, storage, and observability.
---

# Security audit workflow

## 1. Define scope and assets
Identify sensitive data, credentials, incident records, tool capabilities, execution environments, and privileged operations.

## 2. Map trust boundaries
Treat all external and retrieved content as untrusted, including incident text, logs, traces, metrics labels, runbooks, tool results, and model output. Trace these inputs into prompts, memory, tools, persistence, and observability.

## 3. Review controls
- Authentication, resource authorization, least privilege, and fail-closed behavior
- Input validation, payload limits, safe parsing, injection prevention, and rate limiting
- Prompt injection handling and separation of instructions from evidence
- Tool allowlists, per-agent permissions, schema validation, risk levels, audit, and quotas
- Sandbox isolation, filesystem/network/process restrictions, non-root execution, and resource limits
- HITL approval binding, expiry, replay prevention, and execution-time reauthorization
- Redis/PostgreSQL access controls, encryption, TTL, parameterized queries, and least privilege
- Secret redaction and access controls for logs, traces, datasets, and Langfuse
- Dependency, container, CI, and supply-chain controls

## 4. Test negative paths
Create or identify tests for unauthorized tool use, malformed arguments, prompt injection, approval replay/expiry/tampering, secret leakage, sandbox policy violations, and cross-tenant/resource access.

## 5. Report
Provide a trust-boundary summary, prioritized findings, evidence, remediation, and required regression tests. Mark unverified controls as unknown; do not assume they exist.

## Critical rule
A system prompt, CLAUDE.md instruction, or agent description is not a security boundary. Enforcement must exist in application code, Tool Gateway policy, infrastructure isolation, and tests.
