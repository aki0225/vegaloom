from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from .agent_planning import PlanningRequest, planning_goal_binding
from .agent_planning_execution_reservation import PlanningExecutionReservation
from .agent_persistence import read_agent_trace
from .execution_control import RunnerExecutionContext
from .progress import make_execution_progress_reporter
from .redaction import redact_text
from .runner import Runner, RunnerResult
from .workspace_snapshot import ReviewWorkspaceSnapshot


class PreparedPlanningTurn(NamedTuple):
    run_dir: Path
    state_version: int
    request: PlanningRequest
    repo: Path
    before: ReviewWorkspaceSnapshot
    prompt: str
    runner: Runner
    attempt: int
    execution_id: str
    reservation: PlanningExecutionReservation


def planning_attempt(run_dir: Path) -> int:
    try:
        trace = read_agent_trace(run_dir / "trace.jsonl")
    except (OSError, ValueError):
        return 1
    return (
        sum(item.get("event") == "planning_turn_started" for item in trace) + 1
    )


def execute_planning_turn(
    prepared: PreparedPlanningTurn,
    *,
    timeout_seconds: int,
    progress_reporter: Callable[[str, int], None] | None,
) -> RunnerResult:
    try:
        result = prepared.runner.run(
            prepared.prompt,
            prepared.repo,
            sandbox="read-only",
            timeout_seconds=timeout_seconds,
            execution_context=RunnerExecutionContext(
                execution_root=prepared.run_dir,
                execution_dir=(
                    prepared.run_dir
                    / "executions"
                    / "planning"
                    / prepared.execution_id
                ),
                run_id=prepared.run_dir.name,
                step="runner",
                execution_id=prepared.execution_id,
                iteration=prepared.attempt,
                progress_reporter=make_execution_progress_reporter(
                    prepared.run_dir,
                    progress_reporter,
                    iteration=prepared.attempt,
                ),
            ),
        )
    except Exception as exc:
        prepared.reservation.finish_if_unclaimed(None, error=exc)
        raise
    prepared.reservation.finish_if_unclaimed(result)
    return result


def build_planning_prompt(
    *,
    task_id: str,
    user_goal: str,
    source_revision: str,
    project_context: str,
) -> str:
    """构建只读调查指令；结构化输出由 Runner 的 output schema 约束。"""

    binding = planning_goal_binding(user_goal)
    identity_instruction = (
        "- task_id、user_goal 和 source_revision 是任务身份字段，必须逐字复制"
        "本指令给出的值；目标摘要只能写入 contract_proposal.goal。"
        if binding is None else
        "- 逐字复制 task_id 和 source_revision。"
        f"user_goal 固定填写 `{binding}`，上方完整目标用于调查，目标摘要只写入 contract_proposal.goal。"
    )
    return redact_text(
        "\n".join(
            [
                "# Vega 只读调查",
                "",
                f"- task_id：`{task_id}`",
                f"- source revision：`{source_revision}`",
                "",
                "## 用户目标",
                "",
                user_goal,
                "",
                "## 边界",
                "",
                "- 本轮只读调查固定 revision 的代码、测试、配置和调用关系。"
                "不修改文件、Git index、分支或提交，不执行部署、外部写入或数据库写操作。",
                "- 合同只采用用户或仓库对批准后实施的实际约束，不得把本轮限制写入合同。"
                "contract_proposal.non_goals 只列明确排除的实施范围，保留实际只读要求。",
                identity_instruction,
                "- proposal_revision 固定填写 1；重试次数不是 Proposal revision，"
                "不得随 Planning attempt 增长。",
                "- 已确认事实与根因假设分开写，每条事实至少附一个可追查来源。"
                "只填写在固定 revision 中核实过的行号，未核实时 line_start、line_end 填 null。",
                "- 确定候选文件前，先根据项目上下文中的 AGENTS.md 规则索引读取"
                "该文件适用的根规则和目录规则；不要假设 Provider 已自动发现。",
                "- command 引用只记录本轮实际执行的只读命令及结果摘要，不算验证通过证据。",
                "- kind=command 时 command 必须逐字填写实际执行的命令，不能为 null；"
                "无定位行号时 path、line_start、line_end 填 null，以命令本身作为来源；"
                "未保留命令文本的观察不要写成 command 引用。",
                "- verification_suggestions、每个 Work Item 的 verification 和 "
                "additional_check_suggestions 只能逐字复制下方“显式验证命令”；"
                "不要添加“运行”“检查”等前缀、Markdown 反引号或自然语言检查项。",
                "- 拆分前先核对每项实际运行的固定检查和文件授权。中间项未列局部验证时回退到合同验证，"
                "末项合并局部、合同和附加验证。每项必须仅修改本项 likely_files 就能独立通过，不得删减或弱化验证。",
                "- 同一验收必须一起完成的修改合为一项（如实现与调用接入、实现与回归测试），"
                "不要按文件机械拆分。可独立验证的变更可分开。",
                "- 保留用户明确的算法、不变量和验收标准，范围内的技术路线自行选择。",
                "- 代码审查、覆盖范围和人工检查建议应写入 acceptance、risk_notes 或 "
                "implementation_strategy，不能伪装成验证命令。",
                "- Contract Compiler 会拒绝任何未在 `.vega.yaml` 登记的命令，"
                "也不会从自然语言中猜测或提取命令。",
                "- authorized_risk_reviews 固定填写空数组。风险 ID 由 Contract Compiler "
                "根据候选文件和 `.vega.yaml` 的 required_reviews 确定；语义风险写入 "
                "Work Item 的 risk_notes。",
                "- Reviewer 打回后还需要再次审查；若允许 N 次 Reviewer 驱动的 Repair，"
                "max_review_rounds 至少应为 N+1，不能把 repair=1、review=1 写成"
                "看似可修复但实际无法复审的预算。",
                "- 返回提案前核对目标、非目标、验收与工作项是否自洽。"
                "unresolved_questions 只填写会阻止合同成立、需人工裁决的问题，包括无法消解的冲突和"
                "无法确认的业务取舍，不代用户决定。",
                "- 不编造事实。环境待验证、仓库外状态未知、兼容性风险或可采用 fail-closed 默认值的情况，"
                "记入 hypotheses 或 risk_notes，不能仅因尚未验证就阻止批准。",
                "",
                project_context.rstrip(),
                "",
                "只返回符合 PlanningProposal Schema 的 JSON。",
            ]
        )
        + "\n"
    )
