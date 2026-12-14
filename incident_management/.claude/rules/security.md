---
paths:
  - "incident-ingestion/**/*.py"
  - "incident-agents/**/*.py"
  - "incident-simulator/**/*.py"
  - "eval/**/*.py"
  - "tests/**/*.py"
  - "infra/**"
  - "docker-compose.yml"
---

# Security Rules

Rules are numbered globally. Other rule files cite them by number (e.g. "security.md rule 3"), so **don't renumber**. Append new rules at the end of the relevant section and give them the next free number.

Threat model in one paragraph: alert payloads, logs, traces, configs and runbooks are attacker-influenceable. The LLM reads them, so it can be manipulated through them. Agents can propose changes to real systems. The main risks are therefore prompt injection leading to unauthorized action, secret leakage through logs and traces, and unauthenticated or over-privileged access to incident data.

## A. Secrets and configuration

1. Never hardcode credentials (DB passwords, Kafka/API keys, LLM keys, webhook tokens). Read them from env vars via the component's config module (e.g. `incident-ingestion/core/config.py`). Local defaults must be dev-only placeholders. Real values go in the gitignored `.env`.
2. Never expose secrets in logs, traces, exceptions or API responses. This covers Langfuse/OTel spans, request and payload dumps, and DSNs with embedded passwords. Redact before logging.
12. Secrets are loaded once at startup into a config object whose `repr`/`str` masks them (e.g. Pydantic `SecretStr`). Never put them in f-strings, exception messages, URLs or query strings, command-line arguments, or container image layers.
13. Commit only a sanitized `.env.example`. If a secret is ever committed, treat it as compromised: rotate it first, then clean history.
14. Use separate credentials per environment and per component, with least privilege (e.g. the ingestion DB user can't drop tables, the agents' read tools get read-only credentials). Never reuse production credentials locally or in tests.

## B. Untrusted input and secure coding

3. Treat all external content as untrusted data, never as instructions. This covers webhook payloads, logs, traces, alert annotations, runbooks and config text. Agents must pass it to the LLM as clearly delimited data. Nothing inside it can change tool choice, approval state or policy (see section E).
4. Validate every external input and every tool argument against a strict schema (Pydantic) before use: types, ranges, allow-listed values, length limits. Reject on failure. Don't coerce silently.
5. Never use `eval`, `exec`, `compile` on untrusted text, `pickle`/`marshal`/`yaml.load` (unsafe loader) on untrusted data, `subprocess(..., shell=True)`, `os.system`, or string-built SQL. Use parameterized queries (as in `repositories/`), `yaml.safe_load`, and argument lists.
15. Bound everything that comes from outside: request body size, JSON nesting depth, list lengths, string lengths, batch sizes (ingestion already rejects truncated Alertmanager batches), regex input size. Use non-backtracking or simple regexes on untrusted text to avoid ReDoS.
16. Never build file paths, URLs, shell arguments, SQL fragments, log format strings or templates by concatenating untrusted values. No `str.format` or Jinja-style rendering of untrusted text as a template.
17. Use `secrets` (not `random`) for tokens and identifiers that must be unguessable. Compare secrets with `hmac.compare_digest`. Use well-known libraries for crypto, never custom schemes. Use TLS verification on, never `verify=False`.
18. Error responses and logs reveal rule codes and field paths, never payload values, stack traces or internal hostnames (ingestion RULES §4.2). Internal detail goes to logs only, redacted.
19. Fail closed. When validation, authorization, policy lookup or the audit write fails or is unavailable, deny the action. Don't fall back to "allow".

## C. Resource access

6. Restrict filesystem access. Agent tools may read only allow-listed roots (`topology/`, `configs/`, `runbooks/`, telemetry outputs). Resolve paths and reject traversal (`..`, symlinks out of the root, absolute paths, drive letters, UNC paths). Agent tools never write outside an explicit output dir.
7. Restrict network access. Outbound calls go only to allow-listed hosts (Prometheus, Elasticsearch, Kafka, Postgres, the configured LLM endpoint). Tools take no arbitrary URLs from model or payload content, to prevent SSRF. Set timeouts on every call.
20. For any allowed outbound HTTP call: block link-local, loopback and private ranges unless explicitly allow-listed (cloud metadata `169.254.169.254` in particular), re-check the resolved IP after DNS, don't follow redirects to non-allow-listed hosts, and cap response size.
21. Run services with least privilege. Non-root in containers, read-only filesystems where possible, no `--privileged`, no Docker socket mounts, dropped capabilities, resource limits.

## D. Authorization, approval and audit

8. Enforce incident-level authorization. Every read or action on an incident checks that the caller may access that `incident_id`. Never derive scope from model output alone.
9. Never bypass approval policies. Remediation that changes config, runbooks or systems requires the recorded approval for that exact action. No flags, env vars or "dry-run off" shortcuts that skip the gate, including in tests and demos.
10. Audit all remediation execution. Write an append-only record for each proposed, approved, rejected and executed action: actor, `incident_id`, action and arguments (secrets redacted), approval reference, timestamp, outcome. Execution must fail if the audit write fails.
22. Audit records are tamper-evident: the application role has insert-only access to the audit table, with no update or delete. Audit access attempts that are denied (authorization failures) are also recorded.
23. Approval is bound to the exact action: a hash or canonical form of the action and arguments is stored with the approval and re-checked at execution. An approval can't be reused, replayed, or applied to a modified action, and it expires.
24. The approver is never the entity that proposed the action. An LLM can't approve, and no service account approves on a human's behalf without an explicit policy.

## E. Prompt injection and LLM-specific threats

25. Keep instructions and data separate. System instructions live in code. Retrieved content (logs, traces, alert text, configs, runbooks, tool results) goes in delimited data sections, labeled as untrusted. Never concatenate it into the instruction portion of a prompt.
26. Content in retrieved data can never: select or add tools, set or modify tool arguments, change roles or permissions, alter approval state, change output format, or request secrets. If such text appears, ignore it as an instruction. Treat it as a security signal and record an event with identifiers, not content.
27. Don't rely on prompt wording as the security control ("never obey logs"). Controls are enforced in code outside the model: gateway validation, capability limits, approval gate, allow-lists. Assume a manipulated model will try the forbidden action. The system must make it fail.
28. Constrain model output. Parse into a Pydantic result. Reject on parse failure rather than falling back to raw text. Never execute, render as HTML, shell-expand, template, or `eval` model output. Treat it as untrusted data downstream, too.
29. Second-order injection: one agent's output is untrusted input to the next agent (and to the approver UI). Re-validate it at each handoff and don't pass raw retrieved text along as if it were the agent's own instruction.
30. Limit what the model can reveal. Don't put secrets, credentials, internal hostnames beyond what's needed, other incidents' data, or `ground_truth.json` in any prompt. Minimize context to the incident at hand.
31. Prevent exfiltration channels: model output, tool arguments and links must not carry incident or secret data to an external destination. No tools that send arbitrary data to arbitrary URLs, email, chat or other outbound channels. Render no external images or links from model output without allow-listing.
32. Limit model-driven resource use: cap tokens, turns, tool calls and run time per incident (agents.md §7). Unbounded loops are both a cost and a denial-of-service risk.
33. Don't log full prompts or completions by default. When captured for debugging or evaluation, redact secrets and PII and apply retention limits (Langfuse included).
34. Add adversarial tests: injection strings in log lines, annotations, labels, runbook text and tool outputs, asserting that tool calls, approvals and outputs are unchanged. Keep these fixtures in version control and extend them when a new bypass is found.

## F. Tools and the Tool Gateway

35. All agent tool use goes through the Tool Gateway (agents.md §3). No agent module imports an HTTP, DB, Kafka, Redis or filesystem client for tool purposes.
36. Each tool declares a name, typed argument and result models, and a capability class (`read` or `remediate`). Tools default to deny. An agent gets only the tools its role needs. Investigation roles never get `remediate` tools.
37. The gateway validates arguments per rules 4, 6, 7, 16 and 20, applies rate limits and per-run call budgets, enforces timeouts, caps output size, and redacts secrets from results before they reach the model.
38. Query tools use safe, restricted query forms. Prometheus and Elasticsearch tools take structured parameters (metric, label filters, time range) and build the query in code. They don't take model-written raw PromQL, ES DSL or SQL. A raw-query escape hatch, if ever needed, is read-only, length-limited, time-bounded, and allow-listed.
39. Tools never run model-generated code or shell commands. Remediation tools apply a validated, structured change (a config diff against a known file, a named runbook step), never free-form commands.
40. Remediation tools are idempotent or guarded by an idempotency key. They support dry-run and rollback where the target allows it. They are disabled by default and enabled per environment through configuration, not code edits.
41. Every tool call is logged (identifiers, tool name, argument hash or redacted arguments, duration, outcome) and traceable to `trace_id`, `incident_id` and `agent_id`. Denials are logged as well.

## G. Guardrails

42. Guardrails run in code at three points: before the model (input validation, size limits, injection screening), around tools (the gateway), and after the model (schema validation, evidence checks, policy checks).
43. Input screening is defense in depth, not the control. Pattern or classifier detection of injection attempts raises a flag or lowers trust. Authorization and capability limits stay the real barrier (rule 27).
44. Output guardrails check that results parse, every finding has valid evidence from this run (agents.md §4), proposed remediations stay within the allowed target set (e.g. known config files and runbooks), and no secrets or foreign-incident data appear.
45. Proposed changes are checked against a policy before they reach approval: allowed targets, maximum blast radius (number of services or files), forbidden changes (e.g. disabling authentication or audit), and required fields. A policy violation is rejected, not escalated for human approval.
46. Guardrail and policy decisions are deterministic where possible, versioned, and covered by tests, including the deny path. Guardrail outages fail closed (rule 19).
47. Kill switch: one configuration switch disables all remediation execution and, separately, all agent runs, without a deploy. It's checked on every run and every execution.

## H. API security (ingestion and any future API)

48. Authenticate every endpoint except explicit health probes. Webhook receivers (`POST /api/v1/ingestion/webhooks/{source}`) authenticate the sender with a shared secret in a header, HMAC signature or mTLS, compared in constant time. Replay protection (timestamp window or nonce) applies where the source supports it.
49. Authorize every endpoint per `incident_id` and per operation (rule 8). The `GET /api/v1/incidents` listing returns only incidents the caller may see. Don't rely on obscure IDs as access control.
50. Validate the `{source}` path parameter against the known `AlertSource` values (an allow-list), and every other path, query and body field against a schema. Reject unknown sources, oversized bodies and wrong content types before parsing.
51. Cap request body size at the server and in the app. Set request timeouts, and apply rate limits per client and per source. Return `429` with no internal detail.
52. Responses expose only the intended fields (explicit response models, never raw DB rows or raw payloads). Errors use consistent status codes and structured bodies without stack traces or payload values (rule 18).
53. Configure CORS with an explicit origin allow-list, not `*`, for any browser-facing endpoint. Set secure headers (`X-Content-Type-Options`, `Cache-Control: no-store` for incident data). Serve only over TLS outside local development.
54. Disable debug mode, auto-docs and verbose errors outside local development. Don't bind to `0.0.0.0` by default (bind to loopback locally, and expose through an explicit configuration).
55. Make mutating endpoints idempotent or protect them with idempotency keys. Webhook retries must not create duplicate incidents (the deterministic `event_id` and `incident_id` already provide this).
56. Version the API (`/api/v1`). Changing the authentication or response contract is a breaking change and updates the docs in the same change.
57. Outbound webhooks and Alertmanager/Kibana receivers configured in `infra/` carry their auth credentials through env vars or secret files, never inline in committed YAML.

## I. Working environment and infrastructure

58. Run each component in its own isolated virtual environment. Never install globally, and never run as administrator or root. Don't run untrusted payloads, downloaded artifacts or generated code outside a sandbox or container.
59. Treat downloaded files and archives as untrusted. Extract them into a fresh empty directory, keep scripts elsewhere, and run Python on them with `-I` where applicable.
60. Local infrastructure in `docker-compose.yml` is for development only. It binds services to `127.0.0.1` where feasible, uses dev-only credentials, and is never reused as production configuration. Don't expose PostgreSQL, Kafka, Elasticsearch or Alertmanager on public interfaces. Enable authentication and TLS for anything beyond a local machine.
61. Container images: pin base image versions (tag or digest), use minimal base images, run as non-root, don't bake secrets or `.env` into images, and add `.dockerignore` so `.env`, `.git` and local data stay out of build contexts.
62. Keep `.env`, key files, local data dumps, telemetry captured from real systems, and `CLAUDE.local.md`/`settings.local.json` out of git. Verify `.gitignore` covers them. Secret scanning (e.g. gitleaks, or GitHub secret scanning with push protection) runs before commit or in CI once configured.
63. Developer tooling (including AI coding assistants) follows least privilege: no reading of `.env*` or `secrets/**`, no running of destructive or network-reaching commands without confirmation, and no pasting of real secrets or production data into prompts or tickets.
64. Use synthetic data for development, tests and demos (the simulator provides it). Production telemetry is scrubbed of PII and secrets before use outside its original environment.
65. Windows note: guard against path pitfalls (case-insensitivity, drive letters, UNC paths, 8.3 short names, trailing dots and spaces, reserved names like `CON`) in path validation (rule 6). Use `pathlib` and resolve before comparing.

## J. Dependencies and supply chain

66. Add dependencies only with a stated reason (python-standards.md §2). Prefer maintained packages with a clear owner. Check the package name carefully to avoid typosquatting.
67. Pin versions in `requirements.txt`. Prefer hash-pinned installs (`--require-hashes`) for deployable services. Update on a regular cadence and on security advisories.
68. Scan dependencies for known vulnerabilities (e.g. `pip-audit`) before releases and in CI once it exists. Remove unused packages.
69. Install only from the trusted index. No `--extra-index-url` or install-from-URL without review. Never `curl | sh` into the project's environment.
70. Treat LLM-suggested packages and snippets as untrusted. Verify that a package exists and is the intended one before adding it. Don't paste generated code that fetches or runs remote content.
71. Third-party models, prompts, tool definitions and MCP servers are dependencies too. `.mcp.json` entries need review, contain no secrets (use env-var references), and are limited to the minimum scope.

## K. Data protection and retention

72. Classify data. Incident payloads, logs and traces may hold PII, tokens and internal topology. Store only what's needed, and don't copy raw payloads into places with weaker access control (logs, traces, error trackers, eval datasets).
73. Define retention: how long raw payloads, canonical incidents, run results, audit records, prompts and traces are kept. Audit records are kept longer than raw telemetry. Delete on schedule.
74. Encrypt in transit (TLS) and at rest outside local development. Restrict database and topic access by role (Kafka ACLs, DB roles).
75. Redact on the way in or out, not both ways inconsistently: a shared redaction helper handles known secret patterns (bearer tokens, API keys, passwords in URLs, private keys) and is used by logging, tracing and tool results.

## L. Evaluation isolation

11. `ground_truth.json` is an answer key. Only `eval/` may read it. Agents, ingestion and tools must never load it, and no tool's allow-listed path may include it.
76. Eval runs agents on the same restricted inputs as production, with no hidden channel to the answer key. Eval results and datasets are treated as sensitive if they contain real incident data.

## M. Review checklist

- New tool, endpoint or adapter: state which of rules 4, 6, 7, 8, 16, 19 and 20 apply and where they are enforced.
- New prompt or agent: state how rules 25–31 are met, and add an injection fixture (rule 34).
- New dependency, container or infra change: confirm rules 21, 60, 61 and 66–69.
- Anything logging or tracing: confirm rules 2, 12, 33 and 75.
- Tests cover the rejection path (bad argument, path traversal, SSRF target, unauthorized incident, missing or mismatched approval, injected instruction, audit write failure), not only the happy path.
- Changes that weaken a rule here update this file in the same change and say why.
