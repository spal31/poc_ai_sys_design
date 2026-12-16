"""Trusted agent identities. Agents never assert their own identity."""

from typing import Final

MASTER: Final = "master_agent"
METRICS: Final = "metrics_investigator"
LOGS: Final = "logs_investigator"
TRACES: Final = "traces_investigator"
INFRASTRUCTURE: Final = "infrastructure_analyst"
RCA: Final = "rca_analyst"
REMEDY: Final = "remedy_agent"
VERIFICATION: Final = "verification_agent"
EXECUTOR: Final = "remediation_executor"

INVESTIGATORS: Final = (METRICS, LOGS, TRACES, INFRASTRUCTURE)
REASONING_AGENTS: Final = (MASTER, *INVESTIGATORS, RCA, REMEDY, VERIFICATION)
