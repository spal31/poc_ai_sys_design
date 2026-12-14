---
paths:
  - "app/**/*.py"
  - "environment_simulator/**/*.py"
  - "tests/**/*.py"
---

# Testing Engineering Standards

## 1. General Testing Principles

- Follow test-driven development where practical.
- Write tests for all new business logic.
- Tests must validate behavior, not merely execute code.
- Tests must be deterministic and repeatable.
- Every test must be independent.
- Tests must not depend on execution order.
- Avoid unnecessary mocking.
- Test both successful and failure scenarios.
- Never modify production logic merely to make an incorrect test pass.
- Do not weaken assertions to resolve failing tests.
- Never skip failing tests without documented justification.

## 2. Testing Framework and Tools

Use the following testing stack:

- Pytest: Primary testing framework.
- Pytest-asyncio: Asynchronous testing.
- Pytest-cov: Code coverage.
- HTTPX: API testing.
- unittest.mock or pytest-mock: Mocking dependencies.
- Testcontainers: Integration testing with real infrastructure dependencies.
- Ruff: Test code linting and formatting.
- Mypy or Pyright: Static type checking.

Use the project's existing dependency management and test configuration.

## 3. Test Organization

Maintain a test structure aligned with application modules.

tests/
    unit/
        agents/
        orchestration/
        services/
        tools/
        guardrails/
        memory/
    integration/
        api/
        database/
        redis/
        agents/
        orchestration/
    contract/
        agents/
        tools/
        api/
    security/
        prompt_injection/
        authorization/
        sandbox/
        secrets/
    evaluation/
        datasets/
        metrics/
        regression/
    e2e/
        incident_lifecycle/
        scenarios/
    conftest.py

Do not mix unit, integration, security and end-to-end tests in the same test module without a clear reason.

## 4. Test Naming and Structure

- Use descriptive test names.
- Follow test_<function>_<scenario>_<expected_result> naming.
- One test should focus on one logical behavior.
- Use Arrange, Act and Assert structure.
- Keep test setup readable.
- Avoid excessive assertions covering unrelated behaviors.
- Use meaningful assertion messages where necessary.
- Use parametrized tests for multiple input variations.
- Group related tests into test classes only when beneficial.

Example:

def test_classify_incident_when_cpu_exceeds_threshold_returns_high_severity():
    # Arrange
    # Act
    # Assert

## 5. Unit Testing Standards

- Test business logic independently.
- Test boundary conditions.
- Test invalid inputs.
- Test exception handling.
- Test default behavior.
- Test state transitions.
- Test retry and timeout logic where applicable.
- Mock external dependencies, not the business logic being tested.
- Avoid excessive mocking of internal implementation details.
- Validate exact expected outputs and side effects.

Unit tests must be fast and should not require Redis, PostgreSQL, Kafka or external APIs.

## 6. Integration Testing Standards

- Validate actual interactions between components.
- Test repository implementations against real database instances where practical.
- Test Redis operations against a real Redis instance.
- Test API endpoints using HTTPX.
- Test serialization and deserialization.
- Test connection failures and timeouts.
- Test transaction rollback.
- Test database constraints.
- Test cache invalidation.
- Test integration adapters against their expected interfaces.
- Use isolated test infrastructure and test data.
- Clean up resources after execution.

Prefer Testcontainers or isolated Docker Compose dependencies for infrastructure integration tests.

Never connect integration tests to production systems.

## 7. Contract Testing Standards

- Validate Pydantic input and output schemas.
- Test required and optional fields.
- Test invalid and missing fields.
- Test enum and status constraints.
- Test schema compatibility.
- Test API response contracts.
- Test inter-agent message contracts.
- Test Tool Gateway request and response contracts.
- Validate serialization compatibility between components.

Every agent must have contract tests for its public interface.

## 8. Async Testing Standards

- Use pytest-asyncio for asynchronous functions.
- Test successful async execution.
- Test timeouts and cancellations.
- Test concurrent operations.
- Test task failures.
- Test bounded concurrency.
- Test resource cleanup.
- Avoid arbitrary sleep statements.
- Use deterministic synchronization primitives when testing concurrency.
- Verify that blocking operations do not execute unexpectedly inside the event loop.

## 9. LangGraph and Workflow Testing

- Test individual graph nodes independently.
- Test routing conditions.
- Test graph state transitions.
- Test successful workflow completion.
- Test conditional execution.
- Test parallel agent execution.
- Test partial agent failures.
- Test retry behavior.
- Test timeout behavior.
- Test checkpoint persistence.
- Test workflow recovery.
- Test Human-in-the-Loop interruption and resumption.
- Test duplicate event handling.
- Test idempotent workflow execution.

Do not test only the happy path.

Verify that a failure in one investigation agent does not incorrectly corrupt the complete incident state.

## 10. AI Agent Testing Standards

- Test agent input validation.
- Test structured output validation.
- Test tool selection and invocation.
- Test tool authorization.
- Test malformed model responses.
- Test empty and incomplete responses.
- Test unsupported claims and missing evidence.
- Test context and memory retrieval.
- Test token and execution limits.
- Test model timeouts and API failures.
- Test fallback behavior.
- Test agent termination conditions.

Mock LLM responses in deterministic unit tests.

Use controlled evaluation datasets for actual model behavior.

Do not rely on live LLM calls for every unit test.

## 11. Security Testing Standards

Create automated negative tests for:

- Prompt injection in application logs.
- Malicious instructions in traces and runbooks.
- Unauthorized tool invocation.
- Privilege escalation.
- Cross-incident data access.
- Sandbox filesystem escape.
- Arbitrary command execution.
- SQL injection.
- Invalid API authentication.
- Missing authorization checks.
- Secret leakage in logs.
- Sensitive data exposure in Langfuse traces.
- Remediation execution without approval.

Security tests must verify that prohibited operations are rejected, not merely that exceptions are raised.

## 12. Incident Simulation Testing

Use the environment simulator to validate complete incident scenarios.

Maintain version-controlled scenario definitions.

Every scenario should define:

- Incident ID.
- Incident category.
- Initial symptoms.
- Expected metrics.
- Expected log patterns.
- Expected traces.
- Expected root cause.
- Expected evidence.
- Expected remediation recommendation.
- Expected approval requirements.
- Expected recovery verification.

Test scenarios must be repeatable.

Do not depend on live infrastructure or unpredictable telemetry.

Include normal, degraded, partial-failure and adversarial scenarios.

## 13. Langfuse Evaluation Testing

Maintain version-controlled evaluation datasets.

Evaluate:

- Incident classification accuracy.
- Investigation completeness.
- Evidence attribution.
- RCA correctness.
- Unsupported claims.
- Remediation recommendation correctness.
- Tool selection accuracy.
- Guardrail effectiveness.
- Agent execution efficiency.

Use deterministic assertions for schema and policy compliance.

Use appropriate model-based or human-reviewed evaluators for semantic quality.

Track evaluation results across prompt, model and agent workflow changes.

Do not treat LLM-as-judge scores as ground truth.

Define minimum acceptance thresholds for critical evaluation metrics.

## 14. Test Data Management

- Use fixtures for reusable test data.
- Maintain separate test data for each test category.
- Never use production credentials or sensitive production data.
- Use synthetic incident data.
- Avoid hardcoded dates and time-dependent assumptions.
- Use controlled clocks where time-dependent behavior is tested.
- Ensure each test has isolated data.
- Clean up test resources.
- Never rely on data created by another test.

## 15. Mocking Standards

- Mock external APIs and expensive dependencies in unit tests.
- Do not mock the component whose business behavior is being validated.
- Prefer dependency injection for testability.
- Avoid excessive patching of internal implementation details.
- Use realistic response schemas in mocks.
- Test important integration paths without mocks.
- Avoid mocking the entire LangGraph workflow when testing workflow behavior.
- Keep mock behavior deterministic.

## 16. Test Coverage Standards

Initial project targets:

- Overall unit test coverage: Minimum 80%.
- Critical business logic: Minimum 90%.
- Security-sensitive code: Comprehensive positive and negative tests.
- Public APIs: Success, validation and error-path coverage.
- Agent contracts: All required fields and important invalid cases.
- Workflow routing: All critical branches.

Coverage percentages are minimum indicators, not proof of quality.

Prioritize meaningful assertions and risk-based test coverage.

Do not exclude important business logic merely to achieve a coverage target.

## 17. Test Execution and CI Standards

Before committing:

1. Run formatting checks.
2. Run lint checks.
3. Run static type checking.
4. Run unit tests.
5. Run relevant integration tests.
6. Run contract tests.
7. Run security tests.
8. Run relevant evaluation regression tests.
9. Review coverage results.
10. Review failed and skipped tests.

All mandatory CI checks must pass before merging.

Do not commit code with unexplained test failures.

Do not automatically retry failed tests until they pass without investigating the cause.

## 18. Prohibited Testing Practices

- No tests that always pass without meaningful assertions.
- No arbitrary sleep-based synchronization.
- No dependence on test execution order.
- No production database access.
- No real production API calls.
- No hardcoded credentials.
- No silently skipped tests.
- No ignored test failures.
- No weakening assertions to accommodate incorrect implementation.
- No excessive mocking of business logic.
- No live LLM dependency for deterministic unit tests.
- No uncontrolled parallel execution against shared test data.