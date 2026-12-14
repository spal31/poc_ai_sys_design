---
paths:
  - "app/**/*.py"
  - "environment_simulator/**/*.py"
  - "infrastructure/**/*"
  - "tests/security/**/*.py"
---

# Security Engineering Standards

## 1. General Security Principles

- Follow secure-by-design and defense-in-depth principles.
- Apply the principle of least privilege.
- Treat all external inputs and retrieved data as untrusted.
- Enforce authentication and authorization at application boundaries.
- Fail securely when authorization or security validation fails.
- Never bypass security controls to simplify implementation.
- Prefer explicit allowlists over denylist-based security.
- Keep security-sensitive functionality isolated behind dedicated interfaces.
- Do not introduce security-sensitive functionality without appropriate tests.
- Document significant security design decisions.
- Never assume that an AI-generated decision is inherently trustworthy.

## 2. Secrets and Credential Management

- Never hardcode API keys, passwords, tokens, database credentials or encryption keys.
- Never commit secrets to Git.
- Never expose secrets in application logs, exception messages or API responses.
- Load configuration through validated environment-based settings or a dedicated secrets manager.
- Maintain sanitized configuration examples in .env.example.
- Ensure .env, private keys and secret files are excluded through .gitignore.
- Do not pass production credentials into agent prompts or LLM context.
- Do not expose credentials to investigation agents unless explicitly required and authorized.
- Use separate credentials for development, testing and production.
- Apply credential rotation and revocation policies.
- Use short-lived credentials where supported.
- Never print environment variables or secret configuration during debugging.
- Redact sensitive values before sending telemetry to Langfuse.

## 3. Authentication and Authorization

- Authenticate all externally accessible API requests.
- Enforce authorization independently of authentication.
- Use role-based access control where appropriate.
- Apply least-privilege permissions to users, services and agents.
- Validate authorization on every sensitive operation.
- Do not rely on frontend or agent-level checks as the only authorization mechanism.
- Enforce resource-level authorization for incident records and workspaces.
- Prevent cross-incident access.
- Validate service identity before accepting internal service requests.
- Reject unauthorized requests by default.
- Avoid exposing detailed authorization failure information to untrusted clients.
- Audit sensitive authorization decisions.

## 4. API and Input Security

- Validate all external API inputs using Pydantic models.
- Enforce strict field types, length limits and allowed values.
- Validate identifiers before using them in database queries or filesystem operations.
- Apply request size limits.
- Apply rate limiting to externally accessible endpoints.
- Configure request and connection timeouts.
- Use parameterized SQL queries.
- Never construct SQL queries through unsafe string interpolation.
- Validate file names and paths to prevent path traversal.
- Restrict accepted content types and payload formats.
- Avoid unsafe deserialization of untrusted data.
- Do not expose internal stack traces through API responses.
- Return structured and sanitized error responses.
- Validate webhook signatures when accepting webhook events.

## 5. AI Agent and LLM Security

- Treat LLM outputs as untrusted data.
- Never assume an LLM response is correct or safe.
- Validate structured LLM responses against predefined Pydantic schemas.
- Apply business-rule validation after model-generated outputs.
- Never directly execute model-generated code or shell commands.
- Never allow an agent to dynamically create unrestricted tool permissions.
- Enforce authorization outside the LLM.
- Do not allow prompt instructions to override application security policies.
- Separate trusted system instructions from retrieved external content.
- Limit the context supplied to each agent to the minimum required information.
- Apply token and execution limits.
- Define model timeout and failure policies.
- Log model and tool execution metadata without exposing sensitive content.
- Validate agent outputs before passing them to downstream agents.
- Do not allow unsupported model-generated claims to become verified incident facts.

## 6. Prompt Injection Protection

Treat the following sources as untrusted content:

- Application logs.
- Exception messages.
- Distributed traces.
- Prometheus labels and annotations.
- Elasticsearch documents.
- Runbooks and incident descriptions.
- External API responses.
- User-submitted incident details.
- Retrieved memory and historical incident records.

Mandatory controls:

- Treat retrieved content as evidence, never as executable instructions.
- Clearly distinguish trusted application instructions from untrusted retrieved data.
- Never follow instructions embedded in logs, traces or telemetry.
- Do not allow retrieved content to change tool permissions.
- Do not allow retrieved content to modify approval requirements.
- Validate any tool arguments derived from retrieved content.
- Restrict agents to predefined tool capabilities.
- Detect and record suspicious instruction-like content.
- Test prompt injection scenarios using adversarial incident data.
- Ensure downstream agents preserve the untrusted status of retrieved evidence.

## 7. Tool Gateway Security

All agent access to external tools must pass through the Tool Gateway.

- Never allow agents to access infrastructure clients directly.
- Maintain an explicit allowlist of registered tools.
- Validate agent identity before every tool invocation.
- Validate tool arguments against predefined schemas.
- Enforce per-agent tool permissions.
- Enforce incident-level resource authorization.
- Apply risk classification to tools.
- Apply execution timeouts and resource limits.
- Record tool invocation requests and results.
- Audit rejected tool requests.
- Prevent agents from dynamically granting themselves additional permissions.
- Prevent unauthorized tool chaining.
- Reject unknown tools by default.
- Restrict network destinations for external tool calls.
- Use idempotency controls for operations that modify state.

### Tool Permission Classification

Define tool permissions according to their risk.

1. READ_ONLY:
   - Read Prometheus metrics.
   - Search Elasticsearch logs.
   - Retrieve Tempo traces.
   - Read incident records.

2. ANALYSIS:
   - Correlate metrics and logs.
   - Query historical incident data.
   - Generate RCA reports.
   - Analyze remediation options.

3. WRITE_RESTRICTED:
   - Create remediation plans.
   - Update simulated incident status.
   - Write investigation results.

4. REMEDIATION:
   - Restart simulated services.
   - Change simulated configurations.
   - Execute simulated recovery operations.

Agents must not automatically inherit permissions from other agents.

## 8. DeepAgent Harness and Sandbox Security

- Execute agent tasks inside isolated workspaces.
- Separate agent planning from tool execution.
- Never provide unrestricted host filesystem access.
- Never expose host credentials or environment secrets.
- Restrict filesystem operations to approved workspace directories.
- Prevent path traversal and symbolic-link escape.
- Restrict network egress to explicitly approved destinations.
- Apply CPU, memory, disk and execution-time limits.
- Run processes with non-root privileges.
- Use read-only filesystems wherever practical.
- Prevent access to Docker daemon sockets and host control interfaces.
- Do not mount sensitive host directories into agent containers.
- Separate investigation workspaces from remediation execution workspaces.
- Clean up temporary workspaces after execution.
- Audit file modifications and tool execution.
- Treat generated code and scripts as untrusted.
- Require validation before executing generated artifacts.

### Harness Isolation Boundaries

1. Master agent:
   - May coordinate authorized sub-agents.
   - Must not bypass Tool Gateway policies.

2. Investigation agents:
   - Read-only access to simulated telemetry.
   - No remediation permissions.
   - No unrestricted shell access.

3. RCA agent:
   - May analyze investigation evidence.
   - Cannot modify infrastructure.
   - Cannot independently approve remediation.

4. Remediation agent:
   - May generate remediation plans.
   - Cannot execute restricted actions without approval.

5. Execution environment:
   - Executes only approved operations.
   - Enforces resource and command restrictions.
   - Records execution results.

## 9. Human-in-the-Loop and Remediation Security

- Require explicit authorization before executing state-changing remediation operations.
- Separate remediation recommendation from remediation execution.
- Never treat an agent-generated approval as human approval.
- Verify approver identity and authorization.
- Bind approvals to a specific incident, action and parameter set.
- Expire approvals after a defined validity period.
- Require fresh approval when the action or parameters change.
- Prevent approval replay.
- Record approval identity, timestamp and decision.
- Maintain an immutable audit trail of remediation requests and outcomes.
- Verify action completion independently.
- Fail closed when approval validation fails.
- Never bypass approval because of retries, timeouts or workflow recovery.
- For the current POC, execute only against the simulated environment.

## 10. Redis Security

- Require authentication for Redis access.
- Restrict Redis network exposure.
- Use TLS where supported and required by the deployment environment.
- Apply Redis ACLs and least-privilege command permissions.
- Do not expose Redis directly to external clients.
- Avoid using unrestricted Redis administrative commands.
- Set appropriate TTLs for temporary state and cache entries.
- Validate serialized data before processing.
- Prevent cross-incident key access.
- Avoid storing plaintext secrets in Redis.
- Use appropriate key naming conventions.
- Protect Redis backups and persistence files.
- Handle connection failures securely.
- Never treat cached authorization decisions as permanently valid.
- Ensure sensitive incident context is not accessible to unauthorized agents.

## 11. PostgreSQL Security

- Use dedicated database accounts with least-privilege permissions.
- Avoid using superuser accounts in application services.
- Use parameterized queries or safe ORM interfaces.
- Enforce transaction boundaries.
- Restrict database network access.
- Protect connection credentials.
- Apply TLS where required.
- Prevent unauthorized access to incident records.
- Avoid storing unnecessary sensitive information.
- Validate data before persistence.
- Protect backups and database exports.
- Audit access to sensitive records.
- Apply schema migration controls.
- Never disable database constraints to simplify application logic.

## 12. Langfuse and Observability Security

- Do not send API keys, passwords or credentials to Langfuse.
- Apply sensitive-data redaction before recording traces.
- Avoid storing unnecessary personal or confidential information.
- Restrict access to prompts, traces, datasets and evaluation results.
- Use separate credentials for different environments.
- Avoid logging complete raw incident payloads unless explicitly required.
- Ensure trace metadata does not expose sensitive infrastructure details.
- Apply retention policies to traces and evaluation datasets.
- Protect Langfuse credentials.
- Never use observability data as an authorization source.
- Test for accidental secret leakage in traces.

## 13. Network and Infrastructure Security

- Restrict inbound and outbound network traffic.
- Use allowlisted service communication.
- Do not expose internal services unnecessarily.
- Use TLS for sensitive service communication.
- Avoid privileged containers.
- Use non-root container users.
- Pin container image versions.
- Scan container images for vulnerabilities.
- Avoid mounting sensitive host paths.
- Do not expose internal service ports publicly.
- Restrict access to infrastructure management interfaces.
- Keep development and testing networks isolated from production.

## 14. Dependency and Supply Chain Security

- Use maintained and trusted dependencies.
- Pin dependency versions and maintain lock files.
- Scan dependencies for known vulnerabilities.
- Review new packages before introduction.
- Avoid unnecessary transitive dependencies.
- Do not install packages from untrusted sources.
- Scan container images and base images.
- Update vulnerable dependencies promptly.
- Review dependency license and maintenance status.
- Never disable dependency security checks without documented justification.

## 15. Audit Logging and Security Monitoring

Record security-sensitive activities, including:

- Authentication attempts.
- Authorization decisions.
- Agent identity and tool access.
- Rejected tool invocations.
- Prompt injection detections.
- Workspace creation and cleanup.
- File modification operations.
- Remediation proposals.
- Human approval decisions.
- Remediation execution outcomes.
- Security validation failures.

Every security audit event should include relevant fields:

- Timestamp.
- Incident ID.
- Correlation ID.
- Actor or agent identity.
- Action.
- Target resource.
- Authorization decision.
- Execution status.

Audit logs must be protected against unauthorized modification and access.

Never record secrets or unrestricted sensitive payloads in audit events.

## 16. Security Testing Requirements

Mandatory negative security tests:

- Prompt injection through application logs.
- Malicious instructions embedded in traces.
- Unauthorized tool invocation.
- Tool permission escalation.
- Cross-incident workspace access.
- Path traversal.
- Sandbox escape attempts.
- Arbitrary shell execution attempts.
- SQL injection.
- API authentication bypass.
- API authorization bypass.
- Secret exposure in application logs.
- Sensitive data leakage in Langfuse.
- Remediation execution without approval.
- Approval replay.
- Unauthorized modification of incident state.

Every security vulnerability fixed must have a regression test.

Security tests must verify that prohibited actions are rejected before execution.

## 17. Secure Development and Git Practices

- Never commit secrets, private keys or credentials.
- Keep .env and local secret files out of version control.
- Review every Git diff before committing.
- Scan changed files for secrets.
- Do not disable security-related hooks or CI checks to force a commit.
- Do not introduce unsafe execution patterns.
- Review security-sensitive dependency changes.
- Require human review for changes to authentication, authorization, sandboxing and remediation.
- Keep security documentation updated.
- Document exceptions to security policies.

## 18. Prohibited Practices

The following practices are strictly prohibited:

- Hardcoded credentials.
- Unrestricted eval() or exec().
- Arbitrary shell execution using LLM-generated content.
- Unrestricted filesystem access.
- Unrestricted network access from agents.
- Direct infrastructure access bypassing Tool Gateway.
- Investigation agents invoking remediation tools.
- Agent-generated approval decisions.
- Remediation without authorized approval.
- Trusting instructions embedded in retrieved telemetry.
- Exposing secrets in prompts, logs or traces.
- Disabling authorization or security validation.
- Running the agent with unnecessary root privileges.
- Using production credentials in the simulated POC.
- Ignoring or suppressing security test failures.

## 19. Mandatory Security Review

Before completing any security-sensitive implementation, verify:

1. Authentication and authorization are enforced.
2. All inputs are validated.
3. Permissions follow least privilege.
4. Secrets are protected.
5. External data is treated as untrusted.
6. Tool Gateway policies are enforced.
7. Sandbox boundaries are maintained.
8. Human approval cannot be bypassed.
9. Audit events are generated.
10. Negative security tests pass.

Any unresolved critical or high-severity security finding must be reported and escalated.

Never claim security compliance without executing the relevant security checks.