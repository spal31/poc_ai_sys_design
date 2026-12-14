---
paths:
  - "incident-ingestion/**/*.py"
  - "incident-agents/**/*.py"
  - "incident-simulator/**/*.py"
  - "eval/**/*.py"
  - "tests/**/*.py"
---

# Python Engineering Standards

These apply to all components. `incident-ingestion/RULES.md` is stricter for its own code and wins on conflict. Security concerns (secrets, eval/exec, SQL injection, path and network limits) live in [security.md](security.md) and are not repeated here.

## 1. General principles

- Follow PEP 8 and existing project conventions before introducing new ones.
- Prefer simple, readable code over clever code. No speculative abstractions, premature optimization, or design patterns without a concrete requirement. (The Adapter pattern in ingestion is such a requirement.)
- Separate concerns and keep one responsibility per function, class and module.
- Don't duplicate business logic across modules. Reuse existing interfaces before adding new ones.
- Don't mix unrelated refactoring into a feature change.

## 2. Python version and dependencies

- Target Python 3.14 (repo convention) and stay runnable on the local 3.13.
- One `requirements.txt` per service, plus `requirements-dev.txt` for test-only tools. There's no `pyproject.toml` yet. Adding one is a repo-wide decision, not a per-component one.
- A new runtime dependency needs a stated reason. Prefer stdlib, then established, maintained libraries. Avoid deprecated APIs.
- Use a per-component virtual environment. Never install globally.
- Pin versions in `requirements.txt` and note significant additions or upgrades in the change description.

## 3. Naming

- `snake_case` for functions, variables and modules. `PascalCase` for classes. `UPPER_SNAKE_CASE` for constants.
- Names express intent. No unclear abbreviations. Single-letter names only in tiny scopes.
- Leading underscore marks private helpers. Booleans read as `is_`, `has_`, `can_`, `should_`.

## 4. Type safety

- Type hints and explicit return types on every function and method, not only public ones (ingestion RULES §5).
- Use `Protocol`, `TypedDict`, `Enum`, `Literal` and `X | None` over loose types. Avoid `Any` unless a comment gives the reason. Raw payload input is the accepted case.
- Avoid casts. Don't treat type hints as runtime validation: validate at boundaries (see §8).
- Type-check core logic strictly (target: mypy or pyright, see §16).

## 5. Functions and methods

- Small, focused functions. Extract complex conditions instead of nesting deeply.
- Few parameters. Use keyword-only arguments for multiple optional ones.
- No hidden side effects. Return values instead of mutating shared objects or arguments.
- Don't mix DB, network and business logic in one function.
- Make async behavior explicit in the name and signature.

## 6. Classes and objects

- Prefer composition over inheritance. Avoid god classes.
- Lightweight constructors with no I/O. Pass external collaborators in (dependency injection), as services already do with repository, clock and adapter factory.
- Define interfaces with `Protocol` or an ABC when there are multiple implementations (e.g. `OutboxRepository`, `EventPublisher`).
- No singletons or mutable global state. Inject the clock instead of calling `datetime.now()` in logic.

## 7. Architecture and layering

- Organize modules by responsibility: `api/` (HTTP only), `services/` (business rules), `repositories/` (persistence), `messaging/` (broker), `adapters/` (external formats).
- Route handlers stay thin and hold no business logic. SQL lives only in repositories. External systems sit behind adapter or protocol interfaces.
- Domain logic never touches infrastructure clients directly.
- No circular imports. Don't import internals of unrelated modules. Import from a package's public surface.
- Use absolute, top-level imports from the component root. No wildcard imports.

## 8. Data validation and models

- Use Pydantic v2 models for API requests and responses and for important contracts. Don't pass unvalidated dicts around.
- Declare field constraints and defaults. Use `Enum` for fixed state sets. Prefer frozen models.
- Validate external data (webhooks, logs, traces, tool output) before processing. It is never trusted (see security.md rule 3).
- Raw-input models and canonical models keep the strictness settings ingestion RULES §1–2 define.

## 9. Errors and exceptions

- Define domain-specific exceptions. Catch only what you can handle.
- Never use a bare `except:` or swallow exceptions silently. Broad `except Exception` is allowed only at an intentional boundary (worker loop, request handler) and must log and classify.
- Preserve context with `raise ... from err`.
- Don't leak stack traces or payload values to API consumers. Return structured errors with field paths and rule codes.
- Separate transient from permanent failures. Retries are bounded, with exponential backoff and jitter, and only for idempotent operations or ones guarded by an idempotency key (like outbox `event_id`).

## 10. Logging and observability

- Use `logging` with one central configuration. No `print` for application output. Prefer structured (JSON) logs.
- Use levels correctly. Include `correlation_id`, `incident_id` and `trace_id` where they exist.
- Log identifiers, not payloads. No secrets or raw prompts and telemetry without redaction (security.md rule 2).
- Log an exception once, at the layer that handles it. Don't log and re-raise at every layer.
- Hook tracing into the project's observability stack (OpenTelemetry, Langfuse for LLM calls) once agents exist.

## 11. Asynchronous code

- Use `async`/`await` for I/O where the library supports it. Never block the event loop. Wrap unavoidable blocking calls in `asyncio.to_thread`.
- Explicit timeouts on every external call. Pooled clients. Resources closed through context managers or lifecycle hooks.
- No fire-and-forget `asyncio.create_task`: keep a reference, handle cancellation, and bound concurrency (semaphores).
- Don't add async to CPU-bound work without a reason. Sync code is fine where the component is sync (the ingestion outbox worker is).

## 12. Database and Redis

- Explicit transaction boundaries. State change plus outbox event in one transaction.
- Pooled connections. Avoid N+1 queries. Add indexes for real query patterns. Schema lives under `provisioning/`.
- Redis (when used): documented key naming, a TTL on every cache or temporary key, no unbounded keys or collections, handled timeouts and connection errors, explicit invalidation.
- Redis is a cache or working state, never the source of truth for durable incident records. PostgreSQL is.

## 13. LangGraph and agents (applies once `incident-agents/` lands)

- Typed state schema. One responsibility per node. Pydantic contracts for node input and output. Explicit state updates and no mutation of shared state.
- Keep routing separate from business logic. Define retry, timeout and failure policies per node. Make checkpointing and recovery explicit.
- Agent conclusions carry evidence references (log lines, metrics, config paths).
- Investigation agents cannot invoke remediation. Remediation is a separate, approval-gated path (security.md rules 9–10).
- All external tool calls go through a single tool gateway where arguments are validated and calls audited. The gateway doesn't exist yet and must be built before agents call tools.
- Isolate model- and provider-specific code behind an abstraction.

## 14. Configuration

- No hardcoded environment-specific values. Read env vars in one config module per component (e.g. `core/config.py`) into a validated model. Business logic never reads `os.environ`.
- Fail fast when required config is missing.
- Commit a sanitized `.env.example`. Never commit `.env` or secrets.
- Keep dev, test and prod settings separate (test config must not point at real services).

## 15. Documentation

- Docstrings on public classes and functions. Comments explain why, not what.
- Document non-obvious decisions, integration behavior and complex algorithms.
- Update the component `CLAUDE.md`, README and `docs/` in the same change that alters an interface, and keep their examples accurate.
- Record significant architectural decisions as ADRs under `docs/`.

## 16. Code quality and tooling

- Target tooling: Ruff (format and lint) and mypy or pyright (types). **Not yet configured in the repo**. Until a config is added, follow the rules above by hand and don't reformat unrelated code.
- Remove unused imports, dead code and commented-out code. Name magic numbers as constants.
- No placeholder implementations on production paths. Existing empty scaffolds (e.g. `deduplication_service.py`) must be called out in CLAUDE.md, not extended silently.
- Don't suppress lint or type errors without a comment giving the reason.
- Run the component's test suite before committing (see testing.md). Automate lint, types and tests in pre-commit or CI once those exist.

## 17. Prohibited

- Hardcoded secrets. `eval`/`exec`. Wildcard imports. Bare `except`. Silent exception handling.
- Mutable global application state.
- Direct infrastructure access from domain logic.
- Shell execution built from agent-generated or payload content.
- Unbounded retries or concurrency.
- Dependencies added without a reason. Unrelated refactoring inside a feature change.
