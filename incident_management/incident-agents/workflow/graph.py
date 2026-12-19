"""Graph: validate -> plan -> parallel investigators -> RCA -> remedy -> approval ->
executor -> verification -> consolidation. Escalation is an explicit terminal route.

LLM output is only ever a proposal: routing, retries, approval and execution are decided
here, in code.
"""

import functools
import re
import uuid
from datetime import timedelta
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphBubbleUp
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Send, interrupt

from agents.investigators import InvestigatorAgent
from agents.master import MasterAgent, covered_categories, missing_tasks
from agents.rca import RcaAgent
from agents.remedy import RemedyAgent, feedback_for
from agents.runner import AgentRunner
from bootstrap import Platform
from contracts.actions import ApprovalRecord, RemediationProposal, compute_plan_hash
from contracts.ids import IDENTIFIER_PATTERN
from contracts.plan import REQUIRED_AGENTS, AgentTaskResult, InvestigationPlan, InvestigationTask
from executor import RemediationExecutor
from guardrails import ActionRejected, InputRejected
from llm import ReasoningModel
from memory import RemediationRecord
from memory.errors import ConsolidationRefusedError, MemoryStoreError
from verification import RecoveryVerifier
from workflow.evaluation import INCIDENT_COMPLETED, EvaluationSink, emit_stage, stage_for_node
from workflow.state import IncidentStatus, IncidentWorkflowState

State = IncidentWorkflowState

# Structural state only: ids, statuses, counts and codes. Never payloads or approval ids.
_TRACED_KEYS = (
    "incident_status", "plan_source", "investigation_round", "route", "rca_status", "rca_attempts",
    "rca_issues", "remedy_status", "remedy_attempts", "remedy_reasons", "requires_approval", "plan_hash",
    "approval_status", "execution_status", "verification_status",
)


def _structure(state: dict[str, Any]) -> dict[str, Any]:
    summary = {k: state[k] for k in _TRACED_KEYS if k in state}
    if "task_results" in state:
        summary["task_results"] = [
            {"task_id": r.get("task_id"), "status": r.get("status"), "error_code": r.get("error_code"),
             "findings": len(r.get("finding_ids", []))}
            for r in state["task_results"]
        ]
    if "task" in state:  # a Send payload for one investigator
        summary["task_id"] = state["task"].get("task_id")
        summary["agent_id"] = state["task"].get("agent_id")
    if "errors" in state:
        summary["error_codes"] = [e.get("code") for e in state["errors"]]
    return summary



class ApprovalIssuer(Protocol):
    """Owned by the human-in-the-loop layer (see `InMemoryApprovalService`)."""

    def approve(self, proposal: RemediationProposal, *, approved_by: str) -> ApprovalRecord: ...


@dataclass(frozen=True)
class WorkflowDeps:
    platform: Platform
    model: ReasoningModel
    approvals: ApprovalIssuer
    clock: Callable[[], datetime]
    evaluation_sink: EvaluationSink | None = None
    """Optional, read-only observer for the evaluation layer. Cannot influence routing or approval."""


class IncidentWorkflow:
    def __init__(self, deps: WorkflowDeps, checkpointer: BaseCheckpointSaver[Any] | None = None) -> None:
        self._p = deps.platform
        self._approvals = deps.approvals
        self._clock = deps.clock
        runner = AgentRunner(deps.platform, deps.model, clock=deps.clock)
        self._master = MasterAgent(deps.platform, runner, deps.clock)
        self._investigator = InvestigatorAgent(deps.platform, runner, deps.clock)
        self._rca = RcaAgent(deps.platform, runner, deps.clock)
        self._remedy = RemedyAgent(deps.platform, runner, deps.clock)
        self._executor = RemediationExecutor(deps.platform)
        self._verifier = RecoveryVerifier(deps.platform)
        self._checkpointer = checkpointer or InMemorySaver()
        self._tracer = deps.platform.tracer
        self._evaluation = deps.evaluation_sink
        self.graph = self._build()

    # ----- public API -----------------------------------------------------------------

    async def run(self, incident_payload: dict[str, Any]) -> dict[str, Any]:
        """Run until END or the approval interrupt. Resume with `resume(...)`.

        The thread is the incident id: one run per incident. A payload with a missing or
        malformed id is refused, and an incident that already has a run is not started again
        (the existing state is returned), so a redelivered signal cannot re-run or replay."""
        thread = incident_payload.get("incident_id")
        if not isinstance(thread, str) or not re.fullmatch(IDENTIFIER_PATTERN, thread):
            return {"incident_status": IncidentStatus.ESCALATED,
                    "errors": [{"stage": "validate", "code": "invalid_incident_id"}]}
        existing = await self.graph.aget_state(self._config(thread))
        if existing.values:
            return {**existing.values, "already_started": True}
        trace_id = uuid.uuid4().hex
        with self._root_span("run", thread, trace_id) as span:
            result = await self.graph.ainvoke(
                {"incident_payload": incident_payload, "trace_id": trace_id}, self._config(thread)
            )
            self._score(span, result)
            await self._emit_completed(span, result)
            return result

    async def resume(
        self, thread_id: str, *, approved: bool, approved_by: str, plan_hash: str
    ) -> dict[str, Any]:
        """Deliver the human decision. The caller (an authenticated approval API) supplies it.

        `plan_hash` must echo the hash shown in the approval request: the decision is bound
        to what the approver saw, and a different or changed plan is refused."""
        from langgraph.types import Command

        with self._root_span("resume", thread_id, None) as span:
            result = await self.graph.ainvoke(
                Command(resume={"approved": approved, "approved_by": approved_by, "plan_hash": plan_hash}),
                self._config(thread_id),
            )
            self._score(span, result)
            await self._emit_completed(span, result)
            return result

    async def _emit_completed(self, span: Any, result: dict[str, Any]) -> None:  # noqa: ANN401
        """`incident_completed` is emitted once the graph ends, not at the approval pause."""
        if not result.get("__interrupt__"):
            await emit_stage(self._evaluation, INCIDENT_COMPLETED, result, langfuse_trace_id=span.trace_id)

    def _root_span(self, phase: str, thread: str, trace_id: str | None) -> Any:  # noqa: ANN401
        """One trace per run/resume call; both share the incident id as the Langfuse session."""
        return self._tracer.span(
            f"incident_workflow.{phase}",
            kind="chain",
            metadata={"incident_id": thread[:64], "phase": phase, "correlation_id": trace_id,
                      "environment": self._p.settings.environment},
            session_id=thread[:64] or None,
            tags=("incident-agents", self._p.settings.environment),
        )

    @staticmethod
    def _score(span: Any, result: dict[str, Any]) -> None:  # noqa: ANN401
        """Outcome scores for evaluation dashboards; booleans derived from state, not the model."""
        status = result.get("incident_status")
        span.update(metadata={"final_status": status, "awaiting_approval": bool(result.get("__interrupt__")),
                              **_structure(result)})
        if status in (IncidentStatus.RECOVERED, IncidentStatus.ESCALATED, IncidentStatus.RECOVERY_FAILED):
            span.score("incident_recovered", status == IncidentStatus.RECOVERED)
            span.score("incident_escalated", status != IncidentStatus.RECOVERED)
        if "rca_status" in result:
            span.score("rca_validated", result["rca_status"] == "validated")
        if "plan_source" in result:
            span.score("master_plan_fallback", result["plan_source"] == "fallback")
        if "verification_status" in result:
            span.score("recovery_verified", result["verification_status"] == "recovered")

    @staticmethod
    def _store_outage(name: str, state: Any) -> dict[str, Any]:  # noqa: ANN401
        error = {"stage": name, "code": "memory_unavailable"}
        if name == "investigate":  # a parallel branch: record a failed task, never a shared key
            task = state.get("task", {})
            return {
                "task_results": [{"task_id": task.get("task_id", "unknown"),
                                  "agent_id": task.get("agent_id", "unknown"),
                                  "status": "failed", "finding_ids": [], "error_code": "context_unavailable"}],
            }
        return {"halted": True, "incident_status": IncidentStatus.ESCALATED, "errors": [error]}

    @staticmethod
    def _guarded(router: Callable[[Any], Any]) -> Callable[[Any], Any]:
        """Every router escalates once a node reported a store outage."""

        @functools.wraps(router)
        def wrapper(state: Any) -> Any:  # noqa: ANN401
            return "escalate" if state.get("halted") else router(state)

        return wrapper

    def _traced(
        self, name: str, fn: Callable[[Any], Awaitable[dict[str, Any]]]
    ) -> Callable[[Any], Awaitable[dict[str, Any]]]:
        """Wrap a node in a `node:<name>` span. An approval interrupt is not an error."""

        @functools.wraps(fn)
        async def wrapper(state: Any) -> dict[str, Any]:  # noqa: ANN401
            with self._tracer.span(f"node:{name}", kind="chain", metadata=_structure(state)) as span:
                try:
                    update = await fn(state)
                except GraphBubbleUp:
                    span.expect_exit_exception()
                    span.update(metadata={"outcome": "interrupted"})
                    raise
                except MemoryStoreError:
                    # A store outage is data, not a crash: the incident escalates (fail closed).
                    update = self._store_outage(name, state)
                    span.update(metadata={"outcome": "store_unavailable"}, level="ERROR")
                    return update
                span.update(metadata={"result": _structure(update)})
                stage = stage_for_node(name, update)
                if stage is not None:
                    await emit_stage(self._evaluation, stage, {**state, **update}, langfuse_trace_id=span.trace_id)
                return update

        return wrapper

    @staticmethod
    def _config(thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id}}

    # ----- graph ----------------------------------------------------------------------

    def _build(self) -> CompiledStateGraph[Any, Any, Any, Any]:
        g = StateGraph(State)
        g.add_node("validate_incident", self._traced("validate_incident", self._validate_incident))
        g.add_node("master_plan", self._traced("master_plan", self._master_plan))
        g.add_node("investigate", self._traced("investigate", self._investigate))
        g.add_node("validate_findings", self._traced("validate_findings", self._validate_findings))
        g.add_node("rca_agent", self._traced("rca_agent", self._rca_agent))
        g.add_node("remedy_agent", self._traced("remedy_agent", self._remedy_agent))
        g.add_node("approval_request", self._traced("approval_request", self._approval_request))
        g.add_node("approval", self._traced("approval", self._approval))
        g.add_node("executor", self._traced("executor", self._execute))
        g.add_node("recovery_verify", self._traced("recovery_verify", self._verify))
        g.add_node("memory_consolidation", self._traced("memory_consolidation", self._consolidate))
        g.add_node("escalate", self._traced("escalate", self._escalate))

        g.add_edge(START, "validate_incident")
        guard = self._guarded
        g.add_conditional_edges("validate_incident", self._after_validate, ["master_plan", "escalate"])
        g.add_conditional_edges("master_plan", guard(self._dispatch), ["investigate", "escalate"])
        g.add_edge("investigate", "validate_findings")
        g.add_conditional_edges(
            "validate_findings", guard(self._after_findings), ["investigate", "rca_agent", "escalate"]
        )
        g.add_conditional_edges("rca_agent", guard(self._after_rca), ["rca_agent", "remedy_agent", "escalate"])
        g.add_conditional_edges(
            "remedy_agent", guard(self._after_remedy), ["remedy_agent", "approval_request", "escalate"]
        )
        g.add_edge("approval_request", "approval")
        g.add_conditional_edges("approval", guard(self._after_approval), ["executor", "escalate"])
        g.add_conditional_edges("executor", guard(self._after_execute), ["recovery_verify", "escalate"])
        g.add_conditional_edges(
            "recovery_verify", guard(self._after_verify), ["memory_consolidation", "escalate"]
        )
        g.add_edge("memory_consolidation", END)
        g.add_edge("escalate", END)
        return g.compile(checkpointer=self._checkpointer)

    # ----- nodes ----------------------------------------------------------------------

    async def _validate_incident(self, state: State) -> dict[str, Any]:
        payload = state["incident_payload"]
        try:
            incident = await self._p.input_guardrail.validate(payload)
            await self._p.active.put_metadata(incident)
        except InputRejected as err:
            if err.code != "duplicate_incident":
                return {"incident_status": IncidentStatus.ESCALATED, "errors": [{"stage": "validate", "code": err.code}]}
            incident = await self._p.active.get_metadata(str(payload.get("incident_id")))  # resume
            if incident is None:
                return {"incident_status": IncidentStatus.ESCALATED, "errors": [{"stage": "validate", "code": err.code}]}
        except MemoryStoreError:
            return {"incident_status": IncidentStatus.ESCALATED, "errors": [{"stage": "validate", "code": "memory_unavailable"}]}
        return {
            "incident_id": incident.incident_id,
            "environment": incident.environment,
            "incident_status": IncidentStatus.VALIDATED,
            "investigation_round": 0,
            "rca_attempts": 0,
            "remedy_attempts": 0,
        }

    def _after_validate(self, state: State) -> str:
        return "escalate" if state.get("incident_status") == IncidentStatus.ESCALATED else "master_plan"

    async def _master_plan(self, state: State) -> dict[str, Any]:
        plan, source = await self._master.plan(state["incident_id"], trace_id=state["trace_id"])
        return {
            "investigation_plan": plan.model_dump(),
            "plan_source": source,
            "incident_status": IncidentStatus.INVESTIGATING,
        }

    def _dispatch(self, state: State) -> list[Send] | str:
        plan = InvestigationPlan.model_validate(state["investigation_plan"])
        results = [AgentTaskResult.model_validate(r) for r in state.get("task_results", [])]
        pending = missing_tasks(plan, results)
        if not pending:
            return "escalate"
        return [
            Send("investigate", {"incident_id": state["incident_id"], "trace_id": state["trace_id"], "task": t.model_dump()})
            for t in pending
        ]

    async def _investigate(self, state: dict[str, Any]) -> dict[str, Any]:
        """Runs once per Send; parallel branches write to the reducer-backed `task_results`."""
        task = InvestigationTask.model_validate(state["task"])
        result = await self._investigator.run_task(state["incident_id"], task, trace_id=state["trace_id"])
        return {"task_results": [result.model_dump()]}

    async def _validate_findings(self, state: State) -> dict[str, Any]:
        plan = InvestigationPlan.model_validate(state["investigation_plan"])
        results = [AgentTaskResult.model_validate(r) for r in state.get("task_results", [])]
        pending = missing_tasks(plan, results)
        rounds = state.get("investigation_round", 0)
        if not pending:
            return {"route": "rca_agent", "incident_status": IncidentStatus.EVIDENCE_READY}
        if rounds + 1 < self._p.settings.max_investigation_rounds:
            return {"route": "reinvestigate", "investigation_round": rounds + 1}
        # Explicit partial-evidence policy: proceed only if every mandatory category is covered.
        covered = {t.agent_id for t in plan.tasks} - {t.agent_id for t in pending}
        if REQUIRED_AGENTS <= covered:
            return {"route": "rca_agent", "incident_status": IncidentStatus.EVIDENCE_READY}
        return {"route": "escalate", "errors": [{"stage": "investigation", "code": "evidence_incomplete"}]}

    def _after_findings(self, state: State) -> list[Send] | str:
        route = state["route"]
        return self._dispatch(state) if route == "reinvestigate" else route

    async def _rca_agent(self, state: State) -> dict[str, Any]:
        plan = InvestigationPlan.model_validate(state["investigation_plan"])
        results = [AgentTaskResult.model_validate(r) for r in state.get("task_results", [])]
        issues = state.get("rca_issues") or []
        outcome = await self._rca.analyse(
            state["incident_id"],
            required_categories=covered_categories(plan, results),
            trace_id=state["trace_id"],
            feedback="Previous RCA was rejected: " + ", ".join(issues) if issues else "",
        )
        base = {"rca_attempts": state.get("rca_attempts", 0) + 1, "rca_issues": list(outcome.issues)}
        if outcome.status == "validated" and outcome.report is not None:
            return {**base, "rca_status": "validated", "rca_report_id": outcome.report.rca_id,
                    "incident_status": IncidentStatus.RCA_VALIDATED}
        return {**base, "rca_status": outcome.status, "incident_status": IncidentStatus.RCA_PENDING}

    def _after_rca(self, state: State) -> str:
        if state.get("rca_status") == "validated":
            return "remedy_agent"
        if state.get("rca_attempts", 0) < self._p.settings.max_investigation_rounds:
            return "rca_agent"
        return "escalate"

    async def _remedy_agent(self, state: State) -> dict[str, Any]:
        attempt = state.get("remedy_attempts", 0) + 1
        reasons = state.get("remedy_reasons") or []
        outcome = await self._remedy.propose(
            state["incident_id"], attempt=attempt, trace_id=state["trace_id"],
            feedback=feedback_for(reasons),
        )
        update: dict[str, Any] = {
            "remedy_attempts": attempt, "remedy_status": outcome.status, "remedy_reasons": list(outcome.reasons),
        }
        if outcome.status == "ready" and outcome.proposal and outcome.simulation:
            update |= {
                "remediation": outcome.proposal.model_dump(mode="json"),
                "plan_hash": outcome.simulation.plan_hash,
                "requires_approval": outcome.requires_approval,
                "incident_status": IncidentStatus.SANDBOX_VALIDATED,
            }
        return update

    def _after_remedy(self, state: State) -> str:
        if state.get("remedy_status") == "ready":
            return "approval_request"
        retryable = "rca_not_validated" not in state.get("remedy_reasons", [])
        if retryable and state.get("remedy_attempts", 0) < self._p.settings.max_remedy_attempts:
            return "remedy_agent"
        return "escalate"

    async def _approval_request(self, state: State) -> dict[str, Any]:
        """Record the approval deadline before pausing. Runs once: the pause itself re-runs
        `_approval` on resume, so the deadline must already be in checkpointed state."""
        proposal = RemediationProposal.model_validate(state["remediation"])
        if compute_plan_hash(proposal) != state["plan_hash"]:  # plan changed after the sandbox run
            return {"approval_status": "plan_mismatch",
                    "errors": [{"stage": "approval", "code": "plan_hash_mismatch"}]}
        expires = self._clock() + timedelta(seconds=self._p.settings.approval_wait_seconds)
        return {"approval_status": "pending", "approval_expires_at": expires.isoformat(),
                "incident_status": IncidentStatus.AWAITING_APPROVAL}

    async def _approval(self, state: State) -> dict[str, Any]:
        if state.get("approval_status") != "pending":
            return {}  # plan mismatch was already recorded; the router escalates
        proposal = RemediationProposal.model_validate(state["remediation"])
        decision = interrupt({
            "remediation_id": proposal.remediation_id,
            "action_type": proposal.action_type,
            "target": proposal.target,
            "parameters": proposal.parameters,
            "rollback_plan": proposal.rollback_plan,
            "plan_hash": state["plan_hash"],
            "expires_at": state["approval_expires_at"],
        })
        if not isinstance(decision, dict) or decision.get("approved") is not True:
            return {"approval_status": "rejected"}
        approver = decision.get("approved_by")
        if not isinstance(approver, str) or not approver.strip():
            return {"approval_status": "rejected", "errors": [{"stage": "approval", "code": "approver_missing"}]}
        if decision.get("plan_hash") != state["plan_hash"]:  # not what the approver was shown
            return {"approval_status": "plan_mismatch",
                    "errors": [{"stage": "approval", "code": "plan_hash_mismatch"}]}
        if self._clock() > datetime.fromisoformat(state["approval_expires_at"]):
            return {"approval_status": "expired", "errors": [{"stage": "approval", "code": "approval_expired"}]}
        try:
            record = self._approvals.approve(proposal, approved_by=approver.strip())
        except ActionRejected as err:
            return {"approval_status": "rejected", "errors": [{"stage": "approval", "code": err.code}]}
        return {"approval_status": "approved", "approval_id": record.approval_id}

    def _after_approval(self, state: State) -> str:
        return "executor" if state.get("approval_status") == "approved" else "escalate"

    async def _execute(self, state: State) -> dict[str, Any]:
        proposal = RemediationProposal.model_validate(state["remediation"])
        outcome = await self._executor.execute(
            proposal, approval_id=state.get("approval_id"), environment=state["environment"],
            correlation_id=state["trace_id"],
        )
        if outcome.status != "completed":
            return {"execution_status": "rejected", "errors": [{"stage": "executor", "code": outcome.error_code or "rejected"}]}
        return {"execution_status": "completed", "incident_status": IncidentStatus.REMEDIATION_EXECUTED}

    def _after_execute(self, state: State) -> str:
        return "recovery_verify" if state.get("execution_status") == "completed" else "escalate"

    async def _verify(self, state: State) -> dict[str, Any]:
        proposal = RemediationProposal.model_validate(state["remediation"])
        result = await self._verifier.verify(proposal)
        if result.recovered:
            return {"verification_status": "recovered", "incident_status": IncidentStatus.VERIFYING}
        return {
            "verification_status": "failed",
            "incident_status": IncidentStatus.RECOVERY_FAILED,
            "errors": [{"stage": "verification", "code": "recovery_not_verified"}],
        }

    def _after_verify(self, state: State) -> str:
        return "memory_consolidation" if state.get("verification_status") == "recovered" else "escalate"

    async def _consolidate(self, state: State) -> dict[str, Any]:
        proposal = RemediationProposal.model_validate(state["remediation"])
        metadata = await self._p.active.get_metadata(state["incident_id"])
        if metadata is None:
            return {"incident_status": IncidentStatus.ESCALATED, "errors": [{"stage": "consolidation", "code": "missing_incident"}]}
        decision = self._p.action_policy.evaluate(proposal)
        record = RemediationRecord(
            remediation_id=proposal.remediation_id, incident_id=proposal.incident_id,
            service=metadata.service, action_type=proposal.action_type, parameters=proposal.parameters,
            risk_level=decision.risk.value,
            approval_status="approved" if state.get("approval_id") else "not_required",
            execution_status="executed", outcome="success",
            rollback_details=proposal.rollback_plan, created_at=self._clock(),
        )
        try:
            await self._p.consolidation.consolidate(
                state["incident_id"], independently_verified=True, remediation=record
            )
        except (ConsolidationRefusedError, MemoryStoreError):
            return {"incident_status": IncidentStatus.ESCALATED, "errors": [{"stage": "consolidation", "code": "refused"}]}
        return {"incident_status": IncidentStatus.RECOVERED}

    async def _escalate(self, state: State) -> dict[str, Any]:
        incident_id = state.get("incident_id")
        if incident_id:
            try:
                await self._p.active.append_event(
                    incident_id, "escalated", {"errors": [e.get("code") for e in state.get("errors", [])]}
                )
            except MemoryStoreError:
                pass
        status = state.get("incident_status")
        keep = status == IncidentStatus.RECOVERY_FAILED
        return {"incident_status": status if keep else IncidentStatus.ESCALATED}
