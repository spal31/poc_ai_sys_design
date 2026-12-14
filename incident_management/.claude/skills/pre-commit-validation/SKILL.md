---
name: pre-commit-validation
description: Run the repository's local quality gates before committing, including formatting, lint, type checks, tests, secret scanning, and diff review.
---

# Pre-commit validation workflow

## 1. Inspect repository state
- Run `git status --short`.
- Review the staged and unstaged diff.
- Confirm no unrelated files, generated artifacts, local databases, logs, or secrets are included.
- Do not stage or commit on the user's behalf unless explicitly requested.

## 2. Run configured checks
Use the commands actually defined by the repository. Typical Python commands may include:
- `ruff format --check .`
- `ruff check .`
- `pyright` or the configured mypy command
- `pytest`
- `pytest --cov=app --cov-report=term-missing`
- `pip-audit`
- `bandit -r app`
- secret scanning configured by the project

Do not assume every tool is installed. If a command is unavailable, report it rather than silently skipping it.

## 3. Validate project-specific safety
- No secrets or sensitive telemetry in diff.
- No `eval`, `exec`, unsafe shell construction, or unrestricted process execution.
- No agent tool bypass around Tool Gateway.
- No write-capable tools assigned to investigation agents.
- No remediation execution without explicit scoped approval.
- No unrestricted sandbox filesystem/network/host access.
- No tests that rely on real production endpoints.

## 4. Validate tests
Run focused tests, then impacted integration/security/evaluation tests. For model-behavior changes, run the relevant fixed evaluation dataset and compare against the agreed baseline.

## 5. Report
Provide:
- Git status and diff summary
- Commands executed and actual results
- Failures and their likely cause
- Checks not run and why
- Security or release blockers
- Recommendation: READY FOR HUMAN REVIEW or NOT READY

Never claim a clean validation if any required check was skipped or failed.
