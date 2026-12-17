"""Approval records bound to the exact plan, and execution-time verification."""

import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

from contracts import agents
from contracts.actions import ApprovalRecord, RemediationProposal, compute_plan_hash
from guardrails.errors import ActionRejected

_AGENT_IDENTITIES = frozenset(
    value for name, value in vars(agents).items() if name.isupper() and isinstance(value, str)
)


class ApprovalStore(Protocol):
    def get(self, approval_id: str) -> ApprovalRecord | None: ...
    def consume(self, approval_id: str) -> None:
        """Mark an approval used. Raises ActionRejected if it was already used."""
        ...


def _new_approval_id() -> str:
    return f"APR-{secrets.token_hex(8)}"


class InMemoryApprovalService:
    """POC approval service, owned by the human-in-the-loop layer.

    It is deliberately NOT part of `Platform`, so agent-facing code never holds it.
    A real service must authenticate the approver; here `approved_by` is only
    checked not to be one of the agent identities. Approval ids are generated
    server-side and are single-use.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], datetime],
        ttl: timedelta,
        id_factory: Callable[[], str] = _new_approval_id,
    ) -> None:
        self._clock = clock
        self._ttl = ttl
        self._id_factory = id_factory
        self._records: dict[str, ApprovalRecord] = {}
        self._used: set[str] = set()

    def approve(self, proposal: RemediationProposal, *, approved_by: str) -> ApprovalRecord:
        if approved_by in _AGENT_IDENTITIES:
            raise ActionRejected("approver_not_human", "Agents cannot approve actions.")
        now = self._clock().astimezone(UTC)
        self._evict_expired(now)
        record = ApprovalRecord(
            approval_id=self._id_factory(),
            incident_id=proposal.incident_id,
            remediation_id=proposal.remediation_id,
            action_type=proposal.action_type,
            target=proposal.target,
            parameters=dict(proposal.parameters),
            environment=proposal.environment,
            plan_hash=compute_plan_hash(proposal),
            approved_by=approved_by,
            expires_at=now + self._ttl,
        )
        if record.approval_id in self._records:
            raise ActionRejected("approval_exists", "An approval with this id already exists.")
        self._records[record.approval_id] = record
        return record

    def get(self, approval_id: str) -> ApprovalRecord | None:
        return self._records.get(approval_id)

    def consume(self, approval_id: str) -> None:
        if approval_id in self._used:
            raise ActionRejected("approval_used", "Approval has already been used.")
        self._used.add(approval_id)

    def _evict_expired(self, now: datetime) -> None:
        for approval_id in [a for a, r in self._records.items() if r.expires_at <= now]:
            del self._records[approval_id]
            self._used.discard(approval_id)


def verify_approval(
    record: ApprovalRecord | None, proposal: RemediationProposal, *, now: datetime
) -> None:
    """Recompute the plan hash and require the approval to match the exact action."""
    if record is None:
        raise ActionRejected("approval_missing", "No approval found for this action.")
    if record.expires_at <= now:
        raise ActionRejected("approval_expired", "Approval has expired.")
    if record.incident_id != proposal.incident_id or record.remediation_id != proposal.remediation_id:
        raise ActionRejected("approval_mismatch", "Approval does not match this remediation.")
    if record.plan_hash != compute_plan_hash(proposal):
        raise ActionRejected("plan_hash_mismatch", "Approval does not match the exact action plan.")
    if (
        record.action_type != proposal.action_type
        or record.target != proposal.target
        or record.parameters != proposal.parameters
        or record.environment != proposal.environment
    ):
        raise ActionRejected("approval_mismatch", "Approval does not match this remediation.")
