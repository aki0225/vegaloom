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
    regression: str | None = None,
) -> str:
    """构建只读调查指令；结构化输出由 Runner 的 output schema 约束。"""

    binding = planning_goal_binding(user_goal)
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
                "- 在固定 revision 内只读定位改动范围、规则和登记验证。按 AGENTS.md 索引先读根规则"
                "和候选路径各级目录规则。精确检索必要片段，足够编译合同即停。"
                "复现、跑测试、验证假设和实现细节留到执行期。",
                "- 本轮不修改文件、Git index、分支或提交，不执行部署、外部写入或数据库写操作。",
                "- 逐字复制 task_id 和 source_revision。"
                f"user_goal 固定填写 `{binding}`，上方完整目标用于调查，目标摘要只写入 contract_proposal.goal。",
                "- proposal_revision 固定填 1，重试也一样。",
                "- 仅列合同关键事实，逐条附来源，优先文件或符号。"
                "行号须在固定 revision 核实，否则 line_start、line_end 填 null。"
                "command 逐字引用实际只读命令并附短摘要，无定位行号时 path、line_start、line_end 填 null。"
                "避免长命令和粘贴输出，调查不证明验证通过。",
                "- acceptance 只纳入用户要求、项目既有契约或修复直接必要的行为，保留明确的边界场景、算法和不变量。"
                "额外极值、猜测或理想化扩展写入 hypotheses 或 risk_notes，实施范围和预算限于实际所需且获准的边界。"
                "non_goals 只列明确排除的实施范围，保留真实只读要求，勿将本轮调查限制写进实施合同。",
                *([f"- 缺陷修复先核对覆盖。若缺回归且用户、规则和预算允许，将 `{regression}` 与生产文件"
                   "同列入 authority_envelope.allowed_paths 和同一项 likely_files，保留覆盖它的登记验证。"
                   "acceptance 写出能暴露缺陷的最小输入、可观察预期及相邻保持。只追加新例，不改已有测试。"]
                  if regression else []),
                "- 简单修复默认一个工作项。同一验收合并，复杂任务按独立验证拆分，"
                "每项仅修改本项 likely_files 就应通过验证。中间项未列局部验证时用合同验证，末项合并局部、合同和附加验证。",
                "- verification_suggestions、每个 Work Item 的 verification 和 "
                "additional_check_suggestions 只能逐字复制下方“显式验证命令”，不得删减、弱化或添加解释。"
                "未登记命令会被拒绝。",
                "- authorized_risk_reviews 填空数组，由 Contract Compiler 根据候选路径和 risk.required_reviews 确定风险 ID。"
                "语义风险写入 Work Item 的 risk_notes。",
                "- 授权和项目预算允许且未明确禁止时，默认建议 max_verification_retries=1，保留显式 0。"
                "每项首审加 N 次返修需 N+1 轮审查。同一候选补验另计一轮独立审查，不占返修次数，"
                "预留这次补验时 max_review_rounds 至少为 N+2。不得仅重复全套验证充当补验。",
                "- 核对目标、非目标、验收与工作项一致。unresolved_questions 只写阻止合同成立、须人工裁决的冲突或取舍。"
                "其余待验证事项、未知环境或可采用 fail-closed 默认值的情况写入 hypotheses 或 risk_notes。",
                "",
                project_context.rstrip(),
                "",
                "只返回符合 PlanningProposal Schema 的 JSON。",
            ]
        )
        + "\n"
    )
