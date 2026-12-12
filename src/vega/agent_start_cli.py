from __future__ import annotations

import stat
from subprocess import TimeoutExpired
from pathlib import Path

import typer

from .agent_change_contract import ChangeContract, ExecutionPlan, ExecutionWorkItem
from .agent_runtime import SupervisorAgentRuntime
from .cli_support import require_repo_directory
from .git_read import run_git_bytes
from .project_config import load_project_config
from .project_config_provider import project_config_load_issue
from .repository_identity import resolve_git_revision
from .scope_path_matching import matching_patterns, scope_paths_are_case_insensitive


def agent_start(
    repo: Path = typer.Option(..., "--repo", help="目标 Git 仓库根目录。"),
    text: str | None = typer.Option(None, "--text", help="自然语言任务目标。"),
    contract_path: Path | None = typer.Option(
        None, "--contract", help="Change Contract JSON。"
    ),
    execution_plan_path: Path | None = typer.Option(
        None, "--execution-plan", help="Execution Plan JSON。"
    ),
    single_item: bool = typer.Option(
        False, "--single-item", help="仅配合 --contract，将精确文件清单和目标生成一个待批准工作项。",
    ),
) -> None:
    """从自然语言调查或显式合同创建同一条 ChangeRun。"""

    repo = require_repo_directory(repo)
    try:
        runtime = SupervisorAgentRuntime(Path.cwd())
        if single_item and (contract_path is None or text is not None or execution_plan_path is not None):
            raise ValueError("--single-item 仅可与 --contract 配合，不能同时提供 --text 或 --execution-plan")
        if text is not None:
            if contract_path is not None or execution_plan_path is not None:
                raise ValueError("--text 不能与 --contract 或 --execution-plan 同时使用")
            result = runtime.start_planning(repo, goal=text)
            message = "Planning ChangeRun 已创建"
        else:
            if contract_path is None or (execution_plan_path is None and not single_item):
                raise ValueError(
                    "必须提供 --text，或同时提供 --contract 与 --execution-plan"
                )
            contract = _load_change_contract(contract_path)
            plan = (
                _load_execution_plan(execution_plan_path)
                if execution_plan_path is not None else _single_item_plan(repo, contract)
            )
            result = runtime.start_change(repo, contract=contract, execution_plan=plan)
            message = "ChangeRun 已创建"
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"{message}：{result.run_dir.name}")
    typer.echo("")
    typer.echo(runtime.status(result.run_dir.name))


def _single_item_plan(repo: Path, contract: ChangeContract) -> ExecutionPlan:
    try:
        revision = resolve_git_revision(repo)
        if revision is None:
            raise ValueError("目标目录不是 Git 仓库")
        modes = _baseline_modes(repo, revision.commit, contract.authority_envelope.allowed_paths)
    except (RuntimeError, TimeoutExpired) as exc:
        raise ValueError("无法核对 Git 基线，请检查仓库后重试") from exc
    try:
        scope = load_project_config(repo, tracked_only=True, tracked_revision=revision).scope
    except Exception as exc:  # noqa: BLE001 - YAML 和配置校验错误可能包含原文。
        raise ValueError(project_config_load_issue(exc).message) from None
    case_sensitive = not scope_paths_are_case_insensitive(repo)
    envelope = contract.authority_envelope
    forbidden = [*scope.forbidden_paths, *envelope.forbidden_paths]
    for path in envelope.allowed_paths:
        if (
            not _is_file_target(repo, path, modes)
            or matching_patterns(path, forbidden, case_sensitive=case_sensitive)
            or scope.allowed_paths and not matching_patterns(path, scope.allowed_paths, case_sensitive=case_sensitive)
        ):
            raise ValueError("--single-item 需要范围内的精确文件路径，请核对合同或提供 --execution-plan")
    return ExecutionPlan(
        task_id=contract.task_id, contract_revision=contract.contract_revision,
        work_items=[ExecutionWorkItem(
            work_item_id="WI-01", objective=contract.goal, likely_files=envelope.allowed_paths,
        )],
    )


def _baseline_modes(repo: Path, commit: str, paths: list[str]) -> dict[bytes, bytes]:
    # 受管目录来自提交，源工作区可能已移走目录或链接。显式列出父路径以识别非目录祖先。
    targets = {prefix.as_posix() for path in paths for prefix in (Path(path), *Path(path).parents)
               if prefix != Path(".")}
    tree = run_git_bytes(repo, ["git", "--literal-pathspecs", "ls-tree", "-zt", commit, "--", *sorted(targets)])
    modes = {}
    for record in tree.split(b"\0"):
        if record:
            metadata, name = record.split(b"\t", 1)
            modes[name] = metadata.split()[0]
    return modes


def _is_file_target(repo: Path, path: str, modes: dict[bytes, bytes]) -> bool:
    if any(mark in path for mark in "*?["):
        return False
    target = repo / path
    current = repo
    for part in Path(path).parts:
        if part.casefold() == ".git":
            return False
        current /= part
        mode_at_head = modes.get(current.relative_to(repo).as_posix().encode("utf-8"))
        expected = (b"100644", b"100755") if current == target else (b"040000",)
        if mode_at_head is not None and mode_at_head not in expected:
            return False
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            continue  # 允许合同明确列出的新文件。
        if current == target:
            return stat.S_ISREG(mode)
        if not stat.S_ISDIR(mode):
            return False
    return True


def _load_change_contract(path: Path) -> ChangeContract:
    try:
        return ChangeContract.model_validate_json(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise ValueError(f"无法读取 Change Contract：{path.name}") from exc


def _load_execution_plan(path: Path) -> ExecutionPlan:
    try:
        return ExecutionPlan.model_validate_json(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise ValueError(f"无法读取 Execution Plan：{path.name}") from exc
