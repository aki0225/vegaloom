from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Mapping, Sequence

from .agent_approval_policy import bounded_risk_reasons
from .agent_contract import (
    AgentCheckpoint,
    AgentPlan,
    AgentState,
    AgentWorkItem,
    canonical_digest,
)
from .execution_paths import ExecutionPathGuard
from .git_read import run_git_capture
from .models import AgentsInstruction
from .project_config import ProjectConfig
from .redaction import redact_text
from .scope_path_matching import matching_patterns, scope_paths_are_case_insensitive
from .verification import pytest_nodes
from .verification_shell import VERIFICATION_TEMP_PLACEHOLDER, pytest_arguments


DEFAULT_TASK_BRIEF_MAX_BYTES = 32 * 1024


class TaskBriefBudgetExceeded(ValueError):
    pass


@dataclass(frozen=True)
class TaskBrief:
    content: str
    utf8_bytes: int
    sha256: str
    artifact_refs: tuple[str, ...]


def _pytest_paths(command: str) -> set[str]:
    """只识别无筛选的普通 pytest 路径参数，不解释 shell 或猜测默认收集范围。"""
    args = iter(pytest_arguments(command))
    flags = {"-v", "-vv", "-s", "-q", "--disable-warnings", "--tb=short", "--color=no",
             "--rootdir=.", "--confcutdir=.", f"--basetemp={VERIFICATION_TEMP_PLACEHOLDER}/pytest"}
    paths = set()
    for arg in args:
        if arg in flags or (arg == "-p" and next(args, None) == "no:cacheprovider"):
            continue
        if not re.fullmatch(r"(?:\./)?(?:\w[\w.-]*/)*\w[\w.-]*/?", arg):
            return set()
        paths.add(arg.removeprefix("./").rstrip("/"))
    return paths


def _writable_test(repo: Path, path: str, config: ProjectConfig) -> bool:
    target = repo / path
    try:
        ExecutionPathGuard(repo, target.parent).validate_artifact(target)
        if target.exists():
            info = target.stat()
            return info.st_nlink == 1 and bool(info.st_mode & 0o222) and os.access(target, os.R_OK | os.W_OK)
        return (config.budget.max_new_files != 0 and os.access(target.parent, os.W_OK)
                and run_git_capture(repo, ["git", "check-ignore", "--", path]).returncode == 1)
    except (OSError, subprocess.SubprocessError):
        return False


def regression_target(repo: Path, config: ProjectConfig, item: AgentWorkItem | None = None) -> str | None:
    """只提示项目点名、固定命令选中且本项可写的位置，不推断实际收集或覆盖。"""
    policy = config.approval.bounded
    allowed = policy.allowed_paths if policy.enabled else []
    commands = config.verification.commands or []
    selected = {p for cmd in commands if item is None or cmd in item.verification for p in _pytest_paths(cmd)}
    if not selected or any(n in (0, 1) for n in (config.budget.max_changed_files, policy.max_changed_files)):
        return None
    try:
        nodes = pytest_nodes(policy.baseline_check) if policy.baseline_check else []
    except ValueError:
        return None
    protected = {node.split("::")[0].casefold() for node in nodes}
    scope = config.scope
    forbidden = scope.forbidden_paths + (item.forbidden_paths if item else [])
    sensitive = not scope_paths_are_case_insensitive(repo)
    candidates = []
    for path in set(scope.allowed_paths + allowed):
        if not re.fullmatch(r"(?:[\w-]+/)*tests?/(?:[\w-]+/)*(?:test_\w+|\w+_test)\.py", path):
            continue
        if path.casefold() in protected or (item and path not in item.allowed_paths):
            continue
        if not selected.intersection([path, *map(str, PurePosixPath(path).parents)]):
            continue
        if matching_patterns(path, forbidden, case_sensitive=sensitive):
            continue
        if all(not rules or matching_patterns(path, rules, case_sensitive=sensitive)
               for rules in (scope.allowed_paths, allowed)) and _writable_test(repo, path, config):
            candidates.append(path)
    if len(candidates) == 1 and not bounded_risk_reasons(repo, candidates, config):
        return candidates[0]
    return None


def compile_task_brief(
    *,
    plan: AgentPlan,
    work_item_id: str,
    checkpoint: AgentCheckpoint | None = None,
    confirmed_facts: Sequence[str] = (),
    failed_attempts: Sequence[str] = (),
    gate_summary: Mapping[str, str] | None = None,
    artifact_refs: Sequence[str] = (),
    worker_verification: Sequence[str] | None = None,
    regression: str | None = None,
    agents_instructions: Sequence[AgentsInstruction] = (),
    max_bytes: int = DEFAULT_TASK_BRIEF_MAX_BYTES,
) -> TaskBrief:
    if max_bytes < 1:
        raise ValueError("Task Brief 上限必须大于 0")
    if not plan.approval_is_current():
        raise ValueError("只有当前已批准 Plan 可以编译 Task Brief")

    work_item = next(
        (item for item in plan.work_items if item.work_item_id == work_item_id),
        None,
    )
    if work_item is None:
        raise ValueError(f"Plan 中不存在 Work Item：{work_item_id}")
    other_pending_items = [
        f"{item.work_item_id}: {item.objective}"
        for item in plan.work_items
        if item.work_item_id != work_item_id
        and item.status not in {"completed", "superseded"}
    ]

    normalized_refs = tuple(_normalize_artifact_ref(value) for value in artifact_refs)
    if checkpoint is not None:
        normalized_refs = tuple(
            dict.fromkeys([*checkpoint.evidence_refs, *normalized_refs])
        )
    fact_title = (
        "当前已确认事实"
        if confirmed_facts
        else "批准时观察事实（可能已被前序修改改变）"
    )
    fact_values = confirmed_facts or plan.observed_facts

    same_goal = len(plan.work_items) == 1 and plan.user_goal == work_item.objective
    target = [f"{work_item.work_item_id}: {work_item.objective}"]
    sections = [
        ("任务目标（当前 Work Item，本轮唯一修改目标）", target) if same_goal else ("任务目标", [plan.user_goal]),
        ("非目标", plan.non_goals or ["无"]),
        (
            "批准信息",
            [
                f"Goal revision: {plan.goal_revision}",
                f"Plan revision: {plan.plan_revision}",
                f"Approved digest: {plan.approved_digest}",
            ],
        ),
        *([] if same_goal else [("当前 Work Item（本轮唯一修改目标）", target)]),
        (
            "其他未完成 Work Item（本轮不处理）",
            other_pending_items or ["无"],
        ),
        ("允许范围", work_item.allowed_paths or ["未声明"]),
        ("禁止范围", work_item.forbidden_paths or ["未声明"]),
        ("适用项目规则", _render_agents_instruction_refs(agents_instructions)),
        (
            "最终合同条件（全部 Work Item 完成后判断）",
            plan.success_conditions or ["未声明"],
        ),
        *([("缺陷回归", [
            f"返修沿用 `{regression}` 中已有回归，勿削弱测试。"
            if checkpoint and "repair" in checkpoint.pending_actions else
            f"若缺陷未覆盖且规则允许，改生产代码前先在 `{regression}` 追加最小回归，断言目标和相邻保持，不改已有测试。",
        ])] if regression in work_item.allowed_paths and worker_verification is not None else []),
        *_verification_sections(work_item.verification, worker_verification),
        (
            "风险提示",
            [
                f"外部副作用声明：{work_item.external_side_effects}",
                *(work_item.risk_notes or ["无"]),
            ],
        ),
        (fact_title, _complete_lines(fact_values)),
        ("失败尝试", _complete_lines(failed_attempts)),
        ("门禁状态", _render_gate_summary(gate_summary)),
        ("当前现场", _render_checkpoint(checkpoint)),
        ("证据引用", list(normalized_refs) or ["无"]),
        (
            "下一动作",
            [
                "只处理当前 Work Item，即使后续事项位于相同文件，也不要提前实现。"
                "遇到范围变化、未知副作用或证据冲突时停止并请求人工。",
            ],
        ),
    ]
    content = redact_text(_render_markdown(sections))
    size = len(content.encode("utf-8"))
    if size > max_bytes:
        raise TaskBriefBudgetExceeded(
            f"Task Brief 必需内容为 {size} UTF-8 字节，超过 {max_bytes} 字节软上限；"
            "请拆分 Work Item 或人工缩小上下文，不能静默截断。"
        )
    return TaskBrief(
        content=content,
        utf8_bytes=size,
        sha256=canonical_digest({"content": content}),
        artifact_refs=normalized_refs,
    )


def task_brief_manifest(
    brief: TaskBrief,
    *,
    plan: AgentPlan,
    state: AgentState,
    checkpoint: AgentCheckpoint,
) -> dict[str, object]:
    return {
        "schema_version": 2,
        "utf8_bytes": brief.utf8_bytes,
        "sha256": brief.sha256,
        "artifact_refs": list(brief.artifact_refs),
        "goal_revision": plan.goal_revision,
        "plan_revision": plan.plan_revision,
        "approved_plan_digest": plan.approved_digest,
        "current_work_item": state.current_work_item,
        "checkpoint_id": checkpoint.checkpoint_id,
        "workspace_fingerprint": checkpoint.workspace_fingerprint,
    }


def _normalize_artifact_ref(value: str) -> str:
    normalized = value.strip().replace("\\", "/")
    path = PurePosixPath(normalized)
    if (
        not normalized
        or path.is_absolute()
        or normalized.startswith("//")
        or any(part in {"", ".", ".."} for part in path.parts)
        or (len(normalized) >= 2 and normalized[1] == ":")
    ):
        raise ValueError(f"Artifact 引用必须是仓库相对路径：{value}")
    return path.as_posix()


def _complete_lines(values: Sequence[str]) -> list[str]:
    normalized = list(
        dict.fromkeys(value.strip() for value in values if value.strip())
    )
    if not normalized:
        return ["无"]
    return normalized


def _render_gate_summary(gate_summary: Mapping[str, str] | None) -> list[str]:
    if not gate_summary:
        return ["尚无当前门禁结果"]
    return [f"{key}: {value}" for key, value in sorted(gate_summary.items())]


def _render_agents_instruction_refs(
    instructions: Sequence[AgentsInstruction],
) -> list[str]:
    if not instructions:
        return ["未发现适用于当前允许范围的 AGENTS.md。"]
    return [
        "开始修改前按顺序读取这些文件；目录规则只约束各自作用域，"
        "不要只依赖 Provider 自动发现。",
        *[
            f"`{item.path}`（作用域 `{item.scope}`）"
            for item in instructions
        ],
    ]


def _verification_sections(
    gate_verification: Sequence[str],
    worker_verification: Sequence[str] | None,
) -> list[tuple[str, Sequence[str]]]:
    if worker_verification is None:
        return [("验证要求", gate_verification or ["未声明"])]
    if worker_verification and tuple(worker_verification) == tuple(gate_verification):
        checks = ["不重复执行整套固定验证。做最小行为复现和必要验收，保留用户或项目要求的独立检查。"]
    else:
        checks = [cmd for cmd in worker_verification if VERIFICATION_TEMP_PLACEHOLDER not in cmd]
    if checks:
        checks.append("无法安全隔离产物时，说明未跑项及原因，交控制器验证。")
    if any(VERIFICATION_TEMP_PLACEHOLDER in cmd for cmd in gate_verification):
        checks.append("占位符命令仅由控制器执行，勿照搬、猜测路径或自建临时目录。")
    return [
        ("Worker 最小自检", checks or ["未声明"]),
        ("Vega 确定性 Gate（Candidate 冻结后执行）", gate_verification or ["未声明"]),
    ]


def _render_checkpoint(checkpoint: AgentCheckpoint | None) -> list[str]:
    if checkpoint is None:
        return ["尚无 Checkpoint"]
    return [
        f"Checkpoint: {checkpoint.checkpoint_id}",
        f"现场状态: {checkpoint.status}",
        f"外部副作用: {checkpoint.external_side_effects}",
        f"Workspace fingerprint: {checkpoint.workspace_fingerprint}",
        f"changed files: {json.dumps(checkpoint.changed_files, ensure_ascii=False)}",
    ]


def _render_markdown(sections: Sequence[tuple[str, Sequence[str]]]) -> str:
    lines = ["# Vega Task Brief", ""]
    for title, values in sections:
        lines.extend([f"## {title}", ""])
        lines.extend(f"- {value}" for value in values)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
