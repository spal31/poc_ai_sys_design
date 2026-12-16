import asyncio
from typing import Any

import pytest

from bootstrap import Platform
from contracts import agents
from contracts.actions import RemediationProposal
from guardrails import InMemoryApprovalService
from tests.conftest import FakeClock, call, make_context, ready_for_remediation, run

BASE: dict[str, Any] = {
    "remediation_id": "REM-1",
    "action_type": "update_config",
    "target": "payment-service",
    "parameters": {"pool_max_connections": 20},
    "environment": "simulator",
    "rollback_plan": "restore pool_max_connections=10; then restart",  # ';' is valid prose here
}


@pytest.fixture
def plan(opened: Platform) -> dict[str, Any]:
    return {**BASE, "evidence_refs": [ready_for_remediation(opened)]}


def proposal(plan: dict[str, Any], **overrides: Any) -> RemediationProposal:
    return RemediationProposal.model_validate({"incident_id": "INC-1001", **plan, **overrides})


def simulate(platform: Platform, plan: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    return call(platform, agents.REMEDY, "simulate_remediation", {**plan, **overrides})


def apply(platform: Platform, plan: dict[str, Any], approval_id: str | None, **overrides: Any) -> dict[str, Any]:
    return call(platform, agents.EXECUTOR, "apply_approved_remediation", {**plan, **overrides}, approval_id=approval_id)


def grant(approvals: InMemoryApprovalService, plan: dict[str, Any], **overrides: Any) -> str:
    return approvals.approve(proposal(plan, **overrides), approved_by="oncall-alice").approval_id


def pool(platform: Platform) -> int:
    return platform.remediation.state("payment-service")["pool_max_connections"]


def test_simulation_passes_and_changes_no_state(opened: Platform, plan: dict) -> None:
    result = simulate(opened, plan)
    assert result["status"] == "ok"
    assert result["data"]["result"]["passed"] and result["data"]["requires_approval"]
    assert pool(opened) == 10


def test_prose_with_punctuation_is_accepted(opened: Platform, plan: dict) -> None:
    long_rationale = "Increase the pool; it is saturated -- update the config. " * 10
    assert simulate(opened, plan, rationale=long_rationale[:900])["status"] == "ok"


def test_simulation_requires_validated_rca(opened: Platform) -> None:
    evidence = call(opened, agents.METRICS, "get_db_pool_metrics", {"service": "payment-service"})["evidence_ids"][0]
    result = simulate(opened, {**BASE, "evidence_refs": [evidence]})
    assert result["error_code"] == "invalid_arguments" and "RCA" in result["message"]


@pytest.mark.parametrize(
    "overrides,code",
    [
        ({"action_type": "delete_resource", "parameters": {}}, "action_blocked"),
        ({"environment": "production"}, "scope_violation"),  # environment is bound to the trusted context
        ({"parameters": {"pool_max_connections": 900}}, "invalid_parameters"),
        ({"parameters": {}}, "invalid_parameters"),
        ({"parameters": {"pool_max_connections": 20.5}}, "invalid_parameters"),
    ],
)
def test_blocked_actions_never_reach_simulator(opened: Platform, plan: dict, overrides: dict, code: str) -> None:
    assert simulate(opened, plan, **overrides)["error_code"] == code
    assert apply(opened, plan, "APR-X", **overrides)["status"] == "error"
    assert pool(opened) == 10


def test_simulation_rejects_fabricated_evidence(opened: Platform, plan: dict) -> None:
    assert simulate(opened, plan, evidence_refs=["MET-FAKE"])["error_code"] == "invalid_arguments"


def test_plan_without_evidence_rejected(opened: Platform, plan: dict) -> None:
    assert simulate(opened, plan, evidence_refs=[])["error_code"] == "invalid_arguments"


def test_apply_requires_approval_id(opened: Platform, plan: dict) -> None:
    assert apply(opened, plan, None)["error_code"] == "unauthorized"


def test_apply_requires_sandbox_before_approval(opened: Platform, plan: dict, approvals: InMemoryApprovalService) -> None:
    assert apply(opened, plan, grant(approvals, plan))["error_code"] == "sandbox_required"


def test_apply_requires_existing_approval(opened: Platform, plan: dict) -> None:
    simulate(opened, plan)
    assert apply(opened, plan, "APR-NOPE")["error_code"] == "approval_missing"


@pytest.mark.parametrize("fabricated", ["x", "APR-1", "approved"])
def test_restart_pod_with_fabricated_approval_id_rejected(opened: Platform, plan: dict, fabricated: str) -> None:
    restart = {"action_type": "restart_pod", "parameters": {}}
    simulate(opened, plan, **restart)
    assert apply(opened, plan, fabricated, **restart)["error_code"] == "approval_missing"
    assert pool(opened) == 10


@pytest.mark.parametrize("action", ["read_pod_status", "generate_plan"])
def test_non_executable_actions_refused_by_executor(opened: Platform, plan: dict, approvals: InMemoryApprovalService, action: str) -> None:
    overrides = {"action_type": action, "parameters": {}}
    simulate(opened, plan, **overrides)
    result = apply(opened, plan, grant(approvals, plan, **overrides), **overrides)
    assert result["error_code"] == "not_executable"


def test_approved_plan_applies_and_approval_is_single_use(opened: Platform, plan: dict, approvals: InMemoryApprovalService) -> None:
    simulate(opened, plan)
    approval = grant(approvals, plan)
    first = apply(opened, plan, approval)
    assert first["status"] == "ok" and first["data"]["result"]["applied"]
    assert pool(opened) == 20
    assert apply(opened, plan, approval)["error_code"] == "approval_used"


def test_concurrent_double_apply_mutates_once(opened: Platform, plan: dict, approvals: InMemoryApprovalService) -> None:
    simulate(opened, plan)
    approval = grant(approvals, plan)

    async def both() -> list[Any]:
        ctx = make_context(agents.EXECUTOR, approval_id=approval)
        return await asyncio.gather(*(opened.gateway.execute("apply_approved_remediation", plan, ctx) for _ in range(2)))

    results = run(both())
    assert sorted(r.status for r in results) == ["error", "ok"]
    assert pool(opened) == 20


def test_sandbox_pass_for_one_plan_does_not_cover_another(opened: Platform, plan: dict, approvals: InMemoryApprovalService) -> None:
    simulate(opened, plan)  # plan A passes
    other = {"parameters": {"pool_max_connections": 40}}  # plan B never simulated
    assert apply(opened, plan, grant(approvals, plan, **other), **other)["error_code"] == "sandbox_required"


def test_approval_for_different_plan_rejected(opened: Platform, plan: dict, approvals: InMemoryApprovalService) -> None:
    approval = grant(approvals, plan)
    changed = {"parameters": {"pool_max_connections": 40}}
    simulate(opened, plan, **changed)  # sandbox passes for the changed plan, approval still does not match
    assert apply(opened, plan, approval, **changed)["error_code"] == "plan_hash_mismatch"
    assert pool(opened) == 10


def test_rollback_plan_change_after_approval_rejected(opened: Platform, plan: dict, approvals: InMemoryApprovalService) -> None:
    approval = grant(approvals, plan)
    changed = {"rollback_plan": "do something unreviewed"}
    simulate(opened, plan, **changed)
    assert apply(opened, plan, approval, **changed)["error_code"] == "plan_hash_mismatch"


def test_approval_expires(opened: Platform, plan: dict, approvals: InMemoryApprovalService, clock: FakeClock) -> None:
    simulate(opened, plan)
    approval = grant(approvals, plan)
    clock.advance(hours=2)
    assert apply(opened, plan, approval)["error_code"] == "approval_expired"


def test_other_incident_cannot_use_approval(opened: Platform, plan: dict, approvals: InMemoryApprovalService) -> None:
    simulate(opened, plan)
    result = call(opened, agents.EXECUTOR, "apply_approved_remediation", {**plan, "incident_id": "INC-2002"}, approval_id=grant(approvals, plan))
    assert result["error_code"] == "scope_violation"


def test_audit_failure_blocks_mutation_and_records_approval(opened: Platform, plan: dict, approvals: InMemoryApprovalService, monkeypatch: pytest.MonkeyPatch) -> None:
    simulate(opened, plan)
    approval = grant(approvals, plan)

    async def broken(event: Any) -> None:
        raise RuntimeError("audit store down")

    monkeypatch.setattr(opened.audit, "record", broken)
    result = apply(opened, plan, approval)
    assert result["status"] == "error" and pool(opened) == 10  # fail closed: nothing applied


def test_mutating_call_audits_attempt_with_approval_and_plan_hash(opened: Platform, plan: dict, approvals: InMemoryApprovalService) -> None:
    simulate(opened, plan)
    approval = grant(approvals, plan)
    apply(opened, plan, approval)
    attempt = next(e for e in opened.audit.events if e.outcome == "attempted")
    assert attempt.approval_id == approval and attempt.plan_hash and attempt.authorization == "allowed"


def test_status_write_outage_does_not_mask_applied_action(opened: Platform, plan: dict, approvals: InMemoryApprovalService, monkeypatch: pytest.MonkeyPatch) -> None:
    from memory import MemoryUnavailableError

    simulate(opened, plan)
    approval = grant(approvals, plan)

    async def down(*a: object, **k: object) -> None:
        raise MemoryUnavailableError("redis down")

    monkeypatch.setattr(opened.active, "put_section", down)
    result = apply(opened, plan, approval)
    assert result["status"] == "ok" and pool(opened) == 20
