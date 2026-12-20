from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .agent_worker_evidence import load_child_state, load_finish_summary, require_child_quiescent
from .loop_project_policy import apply_runner_defaults, load_stable_start_policy
from .models import BriefInput, BriefState, LoopAutomationState
from .redaction import write_redacted_json_once
from .brief_runtime import ACCEPTANCE_SUPPLEMENT_ARTIFACT
from .verification import CandidateCheck, PYTEST_REPORT, pytest_nodes
from .run_lock import RunMutationLock
from .run_utils import create_run_dir, resolve_run_dir
from .tracked_workspace import normalize_comparison_paths, validate_comparison_base

if TYPE_CHECKING:
    from .agent_change_run import ChangeRunContext
    from .finish_runtime import FinishRuntime
    from .loop_runtime import LoopAutomationRuntime
    from .workspace_inventory import WorkspaceSnapshot


@dataclass(frozen=True)
class CoreChild:
    child_dir: Path
    repo: Path
    finish_runtime: FinishRuntime
    candidate_check: CandidateCheck | None = None

    def verify(
        self,
        runtime: LoopAutomationRuntime,
        *,
        worker_name: str,
        reviewer_name: str,
        commands: Sequence[str],
        retry_baseline: WorkspaceSnapshot | None = None,
        acceptance_supplement: str = "",
    ) -> LoopAutomationState:
        runtime.continue_assist(
            self.child_dir.name,
            self.repo,
            worker_name=worker_name,
            reviewer_name=reviewer_name,
            verify=True,
            verification_commands=list(commands),
            **({"candidate_check": self.candidate_check} if self.candidate_check else {}),
            verification_retry_baseline=retry_baseline,
            **({"acceptance_supplement": acceptance_supplement} if acceptance_supplement else {}),
        )
        return self.finish()

    def finish(self) -> LoopAutomationState:
        self.finish_runtime.run(self.child_dir.name)
        require_child_quiescent(self.child_dir)
        return load_child_state(self.child_dir, self.repo)

    def load_summary(self) -> dict[str, object]:
        # 分开读取，摘要损坏时首次执行仍能记录已核验的 child 状态。
        finish = load_finish_summary(self.child_dir, self.child_dir.name)
        if self.candidate_check and self.candidate_check.requirements:
            verify_case_finish(self.candidate_check, self.child_dir.name, finish)
        return finish


def registered_cases(context: ChangeRunContext) -> CandidateCheck | None:
    """只关联批准文字与固定命令共有的独立节点，不从文字生成选择器。"""
    if context.baseline_check or len(context.execution_plan.work_items) != 1:
        return None
    tokens = [set(text.split()) for text in context.contract.acceptance]
    refs = {word for words in tokens for word in words if ".py::" in word}
    commands = [
        cmd for cmd in context.contract.required_verification
        if PYTEST_REPORT in cmd.split() and refs.intersection(arg.strip('"') for arg in cmd.split())
    ]
    if not commands:
        return None
    if len(commands) != 1:
        raise ValueError("候选专项须唯一登记")
    nodes = pytest_nodes(commands[0])
    return CandidateCheck(commands[0], {
        node: [i for i, words in enumerate(tokens, 1) if node in words] for node in nodes
    })


def verify_case_finish(check: CandidateCheck, child: str, finish: dict) -> dict:
    try:
        latest = finish["iterations"][-1]
        if latest.get("verification_failure_kind") or latest["verification_status"] not in {"passed", "failed"}:
            raise ValueError("候选专项未形成完整验证记录")
        return require_case_row(check, child, latest["iteration"], finish["verification_results"])
    except (IndexError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError("候选专项缺少当前验证记录") from exc


def require_case_row(check: CandidateCheck | None, child: str, iteration: int, records: Sequence[dict]) -> dict:
    """XML 仅在命令结束时采集。回放核对 Core 已冻结结果，不读取临时文件。"""
    if not check:
        return {}
    try:
        record = records[-1]
        [row] = [r for r in record["results"] if r["configured_command"] == check.command]
        if (type(iteration) is not int or type(record["iteration"]) is not int
                or record["iteration"] != iteration or record["run_id"] != child
                or row["case_requirements"] != check.requirements
                or any(type(n) is not int for numbers in row["case_requirements"].values() for n in numbers)):
            raise ValueError
        cases = row["checked_cases"]
        if cases.keys() != check.requirements.keys() or set(cases.values()) - {"passed", "failed"}:
            raise ValueError
        failed = "failed" in cases.values()
        if (type(row["returncode"]) is not int or row["returncode"] != int(failed)
                or row["status"] != ("failed" if failed else "passed")):
            raise ValueError
        return row
    except (ValueError, AttributeError, IndexError, KeyError, TypeError) as exc:
        raise ValueError("候选专项缺证或与当前批准、轮次、执行结果不一致") from exc


def reserve_change_core_child(runtime: LoopAutomationRuntime) -> Path:
    """为先执行 Worker、后冻结 Candidate 的 ChangeRun 预留 child 身份。"""

    run_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}-bug-loop"
    _, run_dir = create_run_dir(runtime.workspace, run_id)
    return run_dir


def initialize_change_core_child(
    runtime: LoopAutomationRuntime,
    run: str,
    brief_input: BriefInput,
    *,
    comparison_base_sha: str,
    comparison_paths: tuple[str, ...],
    acceptance_supplement: str = "",
    baseline: str = "",
) -> Path:
    """在 Candidate Commit 已冻结后初始化预留的 assist Core child。"""

    run_dir = resolve_run_dir(runtime.workspace, run)
    unexpected = {
        path.name
        for path in run_dir.iterdir()
        if path.name != "executions"
    }
    if unexpected:
        raise ValueError(
            f"预留 child 已包含非 execution Artifact：{sorted(unexpected)}"
        )
    repo_path = Path(brief_input.repo_path).resolve()
    config, policy_snapshot, initial_head_sha = load_stable_start_policy(repo_path)
    resolved_base = validate_comparison_base(
        repo_path,
        comparison_base_sha,
        head_sha=initial_head_sha,
    )
    normalized_paths = normalize_comparison_paths(comparison_paths)
    worker_name, reviewer_name = apply_runner_defaults(
        config,
        "codex-exec",
        "codex-exec",
    )
    with RunMutationLock.acquire(run_dir, "loop.start"):
        initialized = runtime._start_locked(
            brief_input,
            "assist",
            worker_name,
            reviewer_name,
            2,
            True,
            run_dir.name,
            run_dir,
            config,
            policy_snapshot,
            initial_head_sha,
            resolved_base,
            normalized_paths,
        )
        if acceptance_supplement or baseline:
            state = LoopAutomationState.model_validate_json((run_dir / "state.json").read_text(encoding="utf-8"))
            if not state.brief_run:
                raise ValueError("验收补充缺少已编译 Brief 绑定")
            brief_dir = resolve_run_dir(runtime.workspace, state.brief_run)
            write_redacted_json_once(brief_dir / ACCEPTANCE_SUPPLEMENT_ARTIFACT, {
                "authority": "untrusted_project_acceptance_snapshot",
                "candidate_sha": initial_head_sha,
                "sources": acceptance_supplement,
                **({"controller_baseline": baseline} if baseline else {}),
            })
            brief_state = BriefState.model_validate_json((brief_dir / "state.json").read_text(encoding="utf-8"))
            brief_state.artifacts.append(ACCEPTANCE_SUPPLEMENT_ARTIFACT)
            brief_state.save(brief_dir / "state.json")
        return initialized
