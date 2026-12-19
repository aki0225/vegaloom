from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .agent_change_task_card import TaskCardSelection
from .agent_change_contract import ExecutionWorkItem
from .agent_contract import AgentPhase, canonical_digest
from .agent_explain_codes import UNKNOWN_SIDE_EFFECTS_GUIDANCE, needs_side_effect_check
from .agent_run import AgentRun
from .agent_runtime_support import load_agent_bundle_with_context
from .redaction import redact_text
from .project_config import load_project_config


if TYPE_CHECKING:
    from .agent_explain import AgentExplanation


_WINDOWS_ABSOLUTE_PATH = re.compile(
    r"(?<![\w])(?:[A-Za-z]:[\\/]|\\\\)"
    r"[^\s`\"'<>|,;，；。!?！？)\]}]+"
)
_POSIX_ABSOLUTE_PATH = re.compile(
    r"(?<![:\w])/(?:home|users|root|tmp|workspace|mnt|opt|private/var|var/(?:folders|tmp))"
    r"(?![\w-])"
    r"(?:/[^/\s`\"'<>|,;，；、。!?！？)\]}]+)*",
    flags=re.IGNORECASE,
)


ChangeOutcome = Literal["completed", "attention_required"]


@dataclass(frozen=True)
class ChangeDriverResult:
    """`vega change` 的稳定结果；不创造新的运行状态或成功语义。"""

    run: AgentRun | None
    outcome: ChangeOutcome
    reason_code: str
    message: str
    safe_actions: tuple[str, ...] = ()
    effective_phase: AgentPhase | None = None
    candidate_sha: str | None = None
    facts: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()

    @classmethod
    def attention(
        cls, run: AgentRun | None, explanation: AgentExplanation | None,
        reason_code: str, message: str, safe_actions: tuple[str, ...],
    ) -> ChangeDriverResult:
        if (run and run.plan.unresolved_decisions and explanation
                and reason_code in {"approval.contract_required", "approval.bounded_rejected"}):
            prefix = "bounded 策略未放行。" if reason_code == "approval.bounded_rejected" else ""
            message = prefix + explanation.reason
        if reason_code == "workflow.needs_human" and explanation and explanation.reason_code == "gate.review.blocked":
            message = explanation.reason
        if (reason_code == "workflow.needs_human" and run
                and run.run_dir.name == run.state.run_id
                and run.state.phase == "needs_human"):
            if needs_side_effect_check(explanation, run.state.run_id):
                message = UNKNOWN_SIDE_EFFECTS_GUIDANCE
            elif (explanation and explanation.run_id == run.state.run_id
                  and explanation.phase == "needs_human" and explanation.source == "decision"
                  and explanation.reason_code in {"gate.risk.blocked", "budget.automatic_repair_exhausted"}
                  and "human.review" in explanation.safe_actions and explanation._risk_guidance):
                message = explanation.reason
        candidate_sha = None
        facts: tuple[str, ...] = ()
        evidence_refs: tuple[str, ...] = ()
        if (reason_code == "workflow.needs_human" and run and run.state.active_candidate_sha
                and explanation and explanation.run_id == run.state.run_id
                and explanation.reason_code == "review.acceptance_missing"
                and "review.supplement" in explanation.safe_actions):
            reason_code = explanation.reason_code
            candidate_sha = run.state.active_candidate_sha
            facts = tuple(explanation.facts)
            evidence_refs = tuple(explanation.evidence_refs)
            message = (
                "验收材料不足。宿主 AI 请核对原候选，在原授权只读范围内主动独立补验，"
                "必要实测齐全或实测明确违反批准要求才用 --acceptance-file 复审一次，"
                "后者标 counterexample=true，无法判断则保持阻断。"
            )
        return cls(
            run=run,
            candidate_sha=candidate_sha,
            facts=facts,
            evidence_refs=evidence_refs,
            effective_phase=explanation.phase if explanation else None,
            outcome="attention_required",
            reason_code=reason_code,
            message=redact_change_message(message),
            safe_actions=tuple(explanation.safe_actions) if explanation else safe_actions,
        )

    @property
    def exit_code(self) -> int:
        return 0 if self.outcome == "completed" else 2

    def as_payload(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "run_id": self.run.run_dir.name if self.run is not None else None,
            **({
                "candidate_sha": self.candidate_sha, "facts": list(self.facts),
                "evidence_refs": list(self.evidence_refs),
            } if self.candidate_sha else {}),
            "phase": self.effective_phase,
            "effective_phase": self.effective_phase,
            "recorded_phase": self.run.state.phase if self.run is not None else None,
            "outcome": self.outcome,
            "reason_code": self.reason_code,
            "message": self.message,
            "safe_actions": list(self.safe_actions),
        }


@dataclass(frozen=True)
class ChangeApprovalSnapshot:
    """绑定用户实际看到的 Contract、Execution Plan 与状态版本。"""

    prompt: str
    state_version: int
    contract_digest: str
    execution_plan_revision: int
    execution_plan_digest: str


def decision_guidance(decisions: list[str]) -> str:
    """问题来自未批准计划，限制展示数量、长度和终端控制字符。"""
    questions = []
    # 先按原文脱敏，再处理控制符并检查规范化后的单行内容，最后才截断。
    for item in decisions[:3]:
        clean = "".join(c if c.isprintable() else " " for c in redact_change_message(item))
        text = redact_change_message(" ".join(clean.split())) or "问题内容无法显示"
        questions.append(text if len(text) <= 120 else text[:119] + "…")
    more = f"（另有 {len(decisions) - 3} 项，见 execution-plan.json）" if len(decisions) > 3 else ""
    return f"请先澄清以下问题，再修订计划：{'；'.join(questions)}{more}"


def build_change_approval_snapshot(
    current: AgentRun, *, provider_timeout_seconds: int | None = None,
) -> ChangeApprovalSnapshot:
    """生成批准页及其机器绑定，供确认返回后做原子校验。"""

    _, state, _, _, context = load_agent_bundle_with_context(
        current.run_dir.parent.parent,
        current.run_dir.name,
    )
    if context is None:
        raise ValueError("当前 Run 缺少 Change Contract")
    contract = context.contract
    execution_plan = context.execution_plan
    if execution_plan.unresolved_decisions:
        raise ValueError(decision_guidance(execution_plan.unresolved_decisions))
    config = load_project_config(context.worktree.worktree_path)
    timeout_source = (
        "项目 verification.timeout_seconds"
        if "timeout_seconds" in config.verification.model_fields_set else "Vega 默认值"
    )
    plan_digest = canonical_digest(execution_plan.model_dump(mode="json"))
    envelope = contract.authority_envelope
    lines = [
        "Vega 需要批准 Change Contract",
        "",
        "一、你正在批准什么",
        f"目标：{contract.goal}",
        "验收条件：",
        *_items(contract.acceptance),
        "必须保持：",
        *_items(contract.invariants),
        "不在本次范围：",
        *_items(contract.non_goals),
        "允许范围：",
        *_items(envelope.allowed_paths),
        "禁止范围：",
        *_items(envelope.forbidden_paths),
        f"最多修改文件数：{envelope.max_changed_files or '未单独限制'}",
        "自动循环预算：",
        f"- repair：{envelope.max_repair_rounds}",
        f"- replan：{envelope.max_auto_replans}",
        f"- review：{envelope.max_review_rounds}",
        f"- verification retry：{envelope.max_verification_retries}",
        "副作用授权：",
        *[
            f"- {name}：{'允许' if enabled else '禁止'}"
            for name, enabled in contract.side_effect_policy.model_dump().items()
        ],
        "风险复核：",
        *_items(contract.authorized_risk_reviews),
        f"范围内风险返修：{'允许' if contract.allow_pending_risk_repair else '不允许'}",
        "最终高风险交付仍需人工确认；返修授权不替代该确认。",
        "验证命令：",
        *_items(contract.required_verification),
        "控制器环境准备（每个批准版本最多一次，失败不重试）：",
        *_items(contract.prepare_commands),
        "",
        "二、执行细节（不改变上述授权范围）",
        "分阶段超时（不是共享总预算）：",
        f"- Provider 单次调用：{str(provider_timeout_seconds) + 's（本次调用）' if provider_timeout_seconds is not None else '由调用决定；当前批准入口未提供'}",
        f"- 固定验证每条命令 / 已登记环境准备每条命令：{config.verification.timeout_seconds}s（来源：{timeout_source}）",
        "已确认事实：",
        *_items(execution_plan.observed_facts),
        "待验证假设：",
        *_items(execution_plan.hypotheses),
        "实现策略：",
        *_items(execution_plan.implementation_strategy),
        "额外检查：",
        *_items(execution_plan.additional_checks),
        "执行步骤：",
        *_render_work_items(execution_plan.work_items),
        "",
        "三、绑定信息",
        f"Task：{contract.task_id}",
        f"Contract revision：{contract.contract_revision}",
        f"Execution Plan revision：{execution_plan.plan_revision}",
        f"Contract digest：{contract.expected_approval_digest()}",
        f"Execution Plan digest：{plan_digest}",
        "",
        "批准当前 Contract 与 Execution Plan？",
    ]
    return ChangeApprovalSnapshot(
        prompt=redact_change_message("\n".join(lines)),
        state_version=state.state_version,
        contract_digest=contract.expected_approval_digest(),
        execution_plan_revision=execution_plan.plan_revision,
        execution_plan_digest=plan_digest,
    )


def render_change_approval_prompt(current: AgentRun) -> str:
    """兼容既有调用方；新批准路径应同时保留机器绑定。"""

    return build_change_approval_snapshot(current).prompt


def _items(values: list[str]) -> list[str]:
    return [f"- {item}" for item in values] or ["- 无"]


def _render_work_items(work_items: list[ExecutionWorkItem]) -> list[str]:
    lines: list[str] = []
    for item in work_items:
        lines.extend(
            [
                f"- {item.work_item_id}",
                f"  目标：{item.objective}",
                f"  依赖：{_inline(item.depends_on)}",
                f"  候选文件：{_inline(item.likely_files)}",
                f"  验证：{_inline(item.verification)}",
                f"  风险说明：{_inline(item.risk_notes)}",
            ]
        )
    return lines


def _inline(values: list[str]) -> str:
    return "；".join(values) if values else "无"


def redact_change_message(value: str) -> str:
    """清理 Change CLI 出站消息中的凭据和本机绝对路径。"""

    safe = redact_text(value)
    safe = _WINDOWS_ABSOLUTE_PATH.sub("<redacted-path>", safe)
    return _POSIX_ABSOLUTE_PATH.sub("<redacted-path>", safe)


def task_card_attention(selection: TaskCardSelection) -> ChangeDriverResult:
    assert selection.reason_code is not None
    assert selection.message is not None
    return ChangeDriverResult(
        run=None,
        outcome="attention_required",
        reason_code=selection.reason_code,
        message=redact_change_message(selection.message),
        safe_actions=selection.safe_actions,
    )
