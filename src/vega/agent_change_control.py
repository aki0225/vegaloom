from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field, ValidationError

from .agent_change_contract import ChangeContract
from .agent_change_fix_packet import write_change_fix_packet
from .agent_change_run import load_change_run_context
from .agent_contract import (
    AgentDecision,
    AgentObservation,
    AgentPlan,
    AgentState,
    NonEmptyText,
    StrictAgentModel,
)
from .agent_persistence import load_agent_checkpoint, read_agent_trace
from .agent_operation import operation_ref
from .redaction import write_redacted_json_once
from .review_contract import ReviewVerdict


class ChangeBudgetSnapshot(StrictAgentModel):
    """当前 Work Item 的确定性预算计数。"""

    run_id: NonEmptyText
    work_item_id: NonEmptyText
    worker_attempts_used: int = Field(ge=0)
    repair_rounds_used: int = Field(ge=0)
    auto_replans_used: int = Field(ge=0)
    review_rounds_used: int = Field(ge=0)
    verification_retries_used: int = Field(ge=0)
    max_repair_rounds: int = Field(ge=0)
    max_auto_replans: int = Field(ge=0)
    max_review_rounds: int = Field(ge=1)
    max_verification_retries: int = Field(ge=0)


@dataclass(frozen=True)
class PreparedChangeDecision:
    decision: AgentDecision
    evidence_refs: tuple[str, ...] = ()
    fix_packet_ref: str | None = None

    @property
    def task_brief_refs(self) -> list[str] | None:
        return [self.fix_packet_ref] if self.fix_packet_ref is not None else None


def requires_final_integration_review(
    context: object,
    *,
    attempt_number: int,
) -> bool:
    """只在累计风险明显高于单 Work Item 审查时追加集成审查。"""

    contract = context.contract
    execution_plan = context.execution_plan
    side_effects = contract.side_effect_policy.model_dump(
        mode="json",
        exclude={"schema_version"},
    )
    return bool(
        len(execution_plan.work_items) > 1
        or contract.contract_revision > 1
        or execution_plan.plan_revision > 1
        or contract.authorized_risk_reviews
        or any(side_effects.values())
        or attempt_number > 1
    )


def candidate_outcome(state: AgentState, work_item_completed: bool) -> str | None:
    if work_item_completed and state.phase in {"ready", "finalizing"}:
        return "accept"
    if state.phase == "ready" and "repair" in state.allowed_actions:
        return "repair"
    return None


def retry_integration_attempts(
    retry_reason: str, run_dir: Path, state: AgentState, plan: AgentPlan,
) -> int:
    """补验及审查超时恢复不新增 Writer；无法取得正计数时保留集成审查。"""
    from .agent_repository_binding import load_run_metadata

    if retry_reason not in {"acceptance_supplement", "reviewer_timeout"}:
        return 2
    context = load_change_run_context(run_dir, state, plan, load_run_metadata(run_dir))
    if context is None:
        return 2
    attempts = change_budget_snapshot(run_dir, state, context.contract).worker_attempts_used
    return attempts if attempts > 0 else 2


def aggregate_final_review_verdict(
    verdicts: list[ReviewVerdict],
    *,
    required_risks: list[str],
) -> str:
    if not verdicts or any(item.verdict == "needs_human" for item in verdicts):
        return "needs_human"
    if any(item.verdict == "request_changes" for item in verdicts):
        return "request_changes"
    disclosed = {
        disclosure.risk_id
        for verdict in verdicts
        for disclosure in verdict.risk_disclosures
    }
    return "approve" if set(required_risks).issubset(disclosed) else "needs_human"


def prepare_change_decision(
    workspace: Path,
    run_dir: Path,
    state: AgentState,
    plan: AgentPlan,
    metadata: dict[str, object],
    observation: AgentObservation,
    decision: AgentDecision,
) -> PreparedChangeDecision:
    context = load_change_run_context(run_dir, state, plan, metadata)
    if context is None:
        return PreparedChangeDecision(decision=decision)
    budget = change_budget_snapshot(
        run_dir,
        state,
        context.contract,
        current_observation=observation,
    )
    guarded = guard_change_decision_budget(decision, budget)
    fix_packet_ref: str | None = None
    if guarded.selected_action == "repair":
        try:
            fix_packet_ref = write_change_fix_packet(
                workspace,
                run_dir,
                state,
                observation,
                guarded,
                budget,
            )
        except ValueError as exc:
            guarded = guarded.model_copy(
                update={
                    "allowed_actions": ["human"],
                    "selected_action": "human",
                    "reason_code": "repair.fix_packet_unavailable",
                    "reason": (
                        "无法生成可信 Fix Packet，自动 Repair 已停止："
                        f"{exc}"
                    ),
                }
            )
    budget_ref = write_change_budget_artifact(
        run_dir,
        guarded,
        budget,
    )
    refs = [budget_ref]
    if fix_packet_ref is not None:
        refs.append(fix_packet_ref)
    return PreparedChangeDecision(
        decision=guarded,
        evidence_refs=tuple(refs),
        fix_packet_ref=fix_packet_ref,
    )


def worker_attempts_used(trace: list[dict[str, object]], work_item_id: str) -> int:
    return sum(
        item.get("event") == "worker_dispatch_committed" and item.get("work_item") == work_item_id
        for item in trace
    )


def change_budget_snapshot(
    run_dir: Path,
    state: AgentState,
    contract: ChangeContract,
    *,
    current_observation: AgentObservation | None = None,
) -> ChangeBudgetSnapshot:
    if state.current_work_item is None:
        raise ValueError("ChangeRun 缺少当前 Work Item，无法计算预算")
    trace = read_agent_trace(run_dir / "trace.jsonl")
    attempts = worker_attempts_used(trace, state.current_work_item)
    auto_replans = sum(
        item.get("event") == "change_execution_plan_auto_applied"
        for item in trace
    )
    verification_retries = sum(
        item.get("event") == "verification_retry_committed"
        and item.get("work_item") == state.current_work_item
        for item in trace
    )
    review_rounds = _review_rounds_for_work_item(
        run_dir,
        state.current_work_item,
        trace,
        current_observation=current_observation,
    )
    envelope = contract.authority_envelope
    return ChangeBudgetSnapshot(
        run_id=state.run_id,
        work_item_id=state.current_work_item,
        worker_attempts_used=attempts,
        repair_rounds_used=max(0, attempts - 1),
        auto_replans_used=auto_replans,
        review_rounds_used=review_rounds,
        verification_retries_used=verification_retries,
        max_repair_rounds=envelope.max_repair_rounds,
        max_auto_replans=envelope.max_auto_replans,
        max_review_rounds=envelope.max_review_rounds,
        max_verification_retries=envelope.max_verification_retries,
    )


def require_change_verification_retry_budget(
    run_dir: Path,
    state: AgentState,
    plan: AgentPlan,
    metadata: dict[str, object],
) -> ChangeBudgetSnapshot | None:
    """ChangeRun 重跑门禁前先消费人工批准的验证重试预算。"""

    context = load_change_run_context(run_dir, state, plan, metadata)
    if context is None:
        return None
    budget = change_budget_snapshot(run_dir, state, context.contract)
    if budget.verification_retries_used >= budget.max_verification_retries:
        raise ValueError(
            "当前 Work Item 的验证重试预算已用完："
            f"{budget.verification_retries_used}/"
            f"{budget.max_verification_retries}"
        )
    return budget


def require_change_review_budget(
    run_dir: Path,
    state: AgentState,
    contract: ChangeContract,
) -> ChangeBudgetSnapshot:
    """启动下一次 Writer 前确认该 Work Item 仍有一次 Review 配额。"""

    budget = change_budget_snapshot(run_dir, state, contract)
    if budget.review_rounds_used >= budget.max_review_rounds:
        raise ValueError(
            "当前 Work Item 的 Review 预算已用完："
            f"{budget.review_rounds_used}/{budget.max_review_rounds}；"
            "必须由人工修改 Contract、调整 Plan 或停止任务"
        )
    return budget


def guard_change_decision_budget(
    decision: AgentDecision,
    budget: ChangeBudgetSnapshot,
) -> AgentDecision:
    """在发布 repair 前确认下一轮仍有 Worker 与 Review 预算。"""

    exhausted: list[str] = []
    if decision.reason_code == "gate.review.blocked":
        if budget.verification_retries_used >= budget.max_verification_retries:
            exhausted.append(f"验证重试 {budget.verification_retries_used}/{budget.max_verification_retries}")
        if budget.review_rounds_used >= budget.max_review_rounds:
            exhausted.append(f"审查 {budget.review_rounds_used}/{budget.max_review_rounds}")
        if exhausted:
            return decision.model_copy(update={"reason": decision.reason + " 已耗尽预算：" + "，".join(exhausted)})
    if decision.selected_action != "repair":
        return decision
    if budget.repair_rounds_used >= budget.max_repair_rounds:
        exhausted.append(
            f"Repair {budget.repair_rounds_used}/{budget.max_repair_rounds}"
        )
    if budget.review_rounds_used >= budget.max_review_rounds:
        exhausted.append(
            f"Review {budget.review_rounds_used}/{budget.max_review_rounds}"
        )
    if not exhausted:
        return decision
    return decision.model_copy(
        update={
            "allowed_actions": ["human"],
            "selected_action": "human",
            "reason_code": "budget.automatic_repair_exhausted",
            "reason": (
                "当前 Work Item 已达到自动停止条件："
                + "，".join(exhausted)
                + "；需要人工决定修改合同、调整计划或停止任务"
            ),
        }
    )


def write_change_budget_artifact(
    run_dir: Path,
    decision: AgentDecision,
    budget: ChangeBudgetSnapshot,
) -> str:
    relative = f"budgets/{decision.decision_id}.json"
    write_redacted_json_once(
        run_dir / relative,
        budget.model_dump(mode="json"),
    )
    return relative


def _review_rounds_for_work_item(
    run_dir: Path,
    work_item_id: str,
    trace: list[dict[str, object]],
    *,
    current_observation: AgentObservation | None = None,
) -> int:
    refs = list(
        dict.fromkeys(
            ref
            for item in trace
            for ref in item.get("artifact_refs", [])
            if isinstance(ref, str) and ref.startswith("observations/")
        )
    )
    if current_observation is not None:
        if current_observation.work_item_id != work_item_id:
            raise ValueError("当前 Observation 与 Review 预算 Work Item 不一致")
        current_ref = (
            f"observations/{current_observation.observation_id}.json"
        )
        if current_ref not in refs:
            refs.append(current_ref)
    total = 0
    observations_root = (run_dir / "observations").resolve()
    for ref in refs:
        path = (run_dir / ref).resolve()
        if not path.is_relative_to(observations_root):
            raise ValueError("Review 预算引用越出 observations 目录")
        try:
            observation = AgentObservation.model_validate_json(
                path.read_text(encoding="utf-8")
            )
        except (OSError, ValidationError) as exc:
            raise ValueError("Review 预算引用的 Observation 无法验证") from exc
        if path.name != f"{observation.observation_id}.json":
            raise ValueError("Review 预算引用的 Observation 身份不一致")
        if (
            observation.work_item_id == work_item_id
            and observation.review != "not_run"
            and not _bound_operation(run_dir, observation, core_only=True)
        ):
            total += 1
    return total


def _bound_operation(run_dir: Path, observation: AgentObservation, *, core_only: bool) -> dict:
    """核对操作身份和哈希；仅核心重算可豁免审查计数。"""

    if observation.operation_id is None:
        return {}
    ref = operation_ref(observation.operation_id)
    if ref not in observation.evidence_refs:
        return {}
    path = (run_dir / ref).resolve(strict=True)
    if not path.is_relative_to(run_dir.resolve(strict=True)):
        raise ValueError("operation 引用越过 run 边界")
    content = path.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    if core_only and (not isinstance(payload, dict) or payload.get("retry_reason") != "core_evidence_recheck"):
        return {}
    kinds = ("verification_retry",) if core_only else ("verification_retry", "worker")
    if (
        not isinstance(payload, dict) or hashlib.sha256(content).hexdigest() != observation.evidence_sha256.get(ref)
        or payload.get("operation_kind") not in kinds
        or payload.get("authority") != "agent_operation"
        or payload.get("run_id") != run_dir.name
        or payload.get("operation_id") != observation.operation_id
        or payload.get("child_run") != observation.child_run
        or payload.get("work_item_id") != observation.work_item_id
    ):
        raise ValueError("operation 身份或哈希无效")
    return payload


def _repair_observation(run_dir: Path, state: AgentState, event: dict) -> AgentObservation:
    from .agent_checkpoint_history import load_checkpoint_source_pair

    refs = event.get("artifact_refs", [])
    [ref] = [r for r in refs if isinstance(r, str) and r.startswith("checkpoints/")]
    path = (run_dir / ref).resolve(strict=True)
    if path.parent != run_dir / "checkpoints":
        raise ValueError("返修 Checkpoint 越界")
    checkpoint = load_agent_checkpoint(path)
    obs_ref, obs, decision_ref, decision = load_checkpoint_source_pair(run_dir, checkpoint)
    if (checkpoint.run_id != state.run_id or checkpoint.current_work_item != state.current_work_item
            or ref != f"checkpoints/{checkpoint.checkpoint_id}.json" or obs.work_item_id != state.current_work_item
            or decision.selected_action != "repair" or decision.source != "deterministic"
            or (event["event"] == "supervisor_repair" and not {obs_ref, decision_ref}.issubset(refs))):
        raise ValueError("返修来源与当前工作项不一致")
    return obs


def repair_submissions(run_dir: Path, state: AgentState):
    """返修和还原各自保留同一来源对，按 Observation 去重，不能只依赖其中一条事件。"""
    if state.run_kind != "change":
        return
    trace = read_agent_trace(run_dir / "trace.jsonl")
    retries = [e.get("operation_id") for e in trace if e.get("event") == "verification_retry_committed"
               and e.get("work_item") == state.current_work_item]
    seen = set()
    for event in trace:
        if (event.get("event") not in ("supervisor_repair", "candidate_restored_for_repair")
                or event.get("work_item") != state.current_work_item):
            continue
        obs = _repair_observation(run_dir, state, event)
        if obs.observation_id in seen:
            continue
        seen.add(obs.observation_id)
        op = _bound_operation(run_dir, obs, core_only=False)
        if obs.reviewer_retry_attempt and not op:
            raise ValueError("返修缺少已绑定的重试操作")
        if op.get("retry_reason") == "acceptance_supplement":
            if op["operation_kind"] != "verification_retry" or obs.operation_id not in retries:
                raise ValueError("补验返修缺少重试预算记录")
            yield obs, op
