from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vega.agent_change_contract import (
    ChangeAuthorityEnvelope,
    ChangeContract,
    ChangeSideEffectPolicy,
    ExecutionPlan,
    ExecutionWorkItem,
)
from vega.agent_recovery import SupervisorAgentRecovery
from vega.agent_run import AgentRun
from vega.agent_runtime import SupervisorAgentRuntime
from vega.agent_runtime_support import load_agent_bundle
from vega.cli_entrypoint import app


def test_cli_bounded_mode_requires_explicit_opt_in_and_repository_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = SupervisorAgentRuntime(workspace)
    started = runtime.start_change(
        repo,
        contract=_contract(),
        execution_plan=_execution_plan(),
    )
    adapter_calls: list[str] = []

    class StaticAdapter:
        def __init__(self, workspace_path: Path, **_: object) -> None:
            self.workspace = workspace_path

        def run_attempt(self, run: str, *, timeout_seconds: int) -> AgentRun:
            assert timeout_seconds == 60
            run_dir, state, plan, _ = load_agent_bundle(self.workspace, run)
            assert state.phase == "ready"
            adapter_calls.append(run)
            stopped = SupervisorAgentRecovery(self.workspace).stop(run, reason="测试执行结束")
            return stopped

    monkeypatch.chdir(workspace)
    monkeypatch.setattr(
        "vega.agent_change_execution.SupervisorAgentProviderAdapter",
        StaticAdapter,
    )
    monkeypatch.setattr(
        "vega.agent_change_driver.ensure_change_provider_ready",
        lambda *_args, **_kwargs: None,
    )

    human = CliRunner().invoke(
        app,
        ["change", "--run", started.run_dir.name, "--timeout", "60", "--worker-permissions", "ask"],
    )

    assert human.exit_code == 2, human.output
    assert "等待人工批准" in human.output
    assert adapter_calls == []
    _, state, _, _ = load_agent_bundle(workspace, started.run_dir.name)
    assert state.phase == "awaiting_approval"

    bounded = CliRunner().invoke(
        app,
        [
            "change",
            "--run",
            started.run_dir.name,
            "--timeout",
            "60",
            "--approval",
            "bounded",
        ],
    )

    assert bounded.exit_code == 2, bounded.output
    assert "bounded 策略已批准当前 Contract" in bounded.output
    assert adapter_calls == [started.run_dir.name]
    run_dir, state, _, _ = load_agent_bundle(workspace, started.run_dir.name)
    assert state.phase == "stopped"
    contract = json.loads(
        (run_dir / "change-contract.json").read_text(encoding="utf-8")
    )
    assert contract["approval_source"] == "bounded"
    assert contract["approval_policy_id"] == "low-risk-v1"
    assert len(contract["approval_policy_digest"]) == 64
    assert contract["approval_policy_revision"] == _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "case",
    [
        "policy_disabled",
        "unresolved_decision",
        "side_effect",
        "risk_path",
        "scope",
        "budget",
        "verification",
        "environment_prepare",
    ],
)
def test_bounded_approval_rejects_unclear_or_high_risk_contracts(
    tmp_path: Path,
    case: str,
) -> None:
    repo = _repo(
        tmp_path / "repo",
        policy_enabled=case != "policy_disabled",
        policy_allowed_paths=(
            ["docs/**"]
            if case == "scope"
            else ["src/**", "tests/**"]
        ),
        policy_max_changed_files=1 if case == "budget" else 4,
        required_review=case == "risk_path",
    )
    contract = _contract()
    plan = _execution_plan()
    if case == "unresolved_decision":
        plan = plan.model_copy(
            update={"unresolved_decisions": ["需要确认公共行为"]}
        )
    elif case == "side_effect":
        contract = contract.model_copy(
            update={
                "side_effect_policy": ChangeSideEffectPolicy(
                    public_api_change=True
                )
            }
        )
    elif case == "risk_path":
        contract = contract.model_copy(
            update={"authorized_risk_reviews": ["sensitive"]}
        )
    elif case == "verification":
        plan = plan.model_copy(
            update={
                "work_items": [
                    plan.work_items[0].model_copy(
                        update={"verification": ["python -m pytest -q tests/other"]}
                    )
                ]
            }
        )
    elif case == "environment_prepare":
        contract = contract.model_copy(update={"prepare_commands": ["python prepare.py"]})

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = SupervisorAgentRuntime(workspace)
    started = runtime.start_change(
        repo,
        contract=contract,
        execution_plan=plan,
    )

    result = runtime.approve_bounded(started.run_dir.name)

    assert result.state.phase == "awaiting_approval"
    assert result.state.active_child_run is None
    persisted = json.loads(
        (result.run_dir / "change-contract.json").read_text(encoding="utf-8")
    )
    assert persisted["approved"] is False
    assert not (result.run_dir / "task-brief.md").exists()
    trace = [
        json.loads(line)
        for line in (result.run_dir / "trace.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert trace[-1]["event"] == "bounded_approval_rejected"


def test_bounded_approval_becomes_stale_when_policy_changes(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = SupervisorAgentRuntime(workspace)
    started = runtime.start_change(
        repo,
        contract=_contract(),
        execution_plan=_execution_plan(),
    )
    approved = runtime.approve_bounded(started.run_dir.name)
    contract_path = approved.run_dir / "change-contract.json"
    original_contract = ChangeContract.model_validate_json(contract_path.read_text(encoding="utf-8"))
    revised_plan = _execution_plan().model_copy(deep=True, update={"plan_revision": 2})
    revised_plan.work_items[0].objective += "；人工纠正实现安排"
    pending = runtime.revise_change(
        approved.run_dir.name, proposed_contract=original_contract,
        proposed_execution_plan=revised_plan, request_approval=True,
    )
    assert pending.state.phase == "awaiting_approval"
    assert runtime.approve_bounded(pending.run_dir.name).state.phase == "awaiting_approval"
    approved = runtime.approve(pending.run_dir.name, actor="人工计划批准者")
    assert ChangeContract.model_validate_json(
        contract_path.read_text(encoding="utf-8"),
    ).model_dump() == original_contract.model_dump()
    assert original_contract.approval_source == "bounded"
    trace = (approved.run_dir / "trace.jsonl").read_text(encoding="utf-8")
    assert "人工计划批准者" in trace
    metadata = json.loads(
        (approved.run_dir / "agent-run.json").read_text(encoding="utf-8")
    )
    managed_repo = Path(metadata["repo_path"])
    config_path = managed_repo / ".vega.yaml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            "max_changed_files: 4",
            "max_changed_files: 3",
            1,
        ),
        encoding="utf-8",
        newline="\n",
    )

    with pytest.raises(ValueError, match="bounded 批准已过期"):
        runtime.status(approved.run_dir.name)


def _contract() -> ChangeContract:
    return ChangeContract(
        task_id="task-bounded",
        goal="修复示例函数",
        acceptance=["示例函数返回 2"],
        non_goals=["不修改其他模块"],
        required_verification=["python -m pytest -q"],
        authority_envelope=ChangeAuthorityEnvelope(
            allowed_paths=["src/example.py", "tests/test_example.py"],
            max_changed_files=2,
            max_repair_rounds=1,
            max_auto_replans=0,
        ),
    )


def _execution_plan() -> ExecutionPlan:
    return ExecutionPlan(
        task_id="task-bounded",
        contract_revision=1,
        work_items=[
            ExecutionWorkItem(
                work_item_id="WI-01",
                objective="修改实现并补回归测试",
                likely_files=["src/example.py", "tests/test_example.py"],
                verification=["python -m pytest -q"],
            )
        ],
    )


def _repo(
    path: Path,
    *,
    policy_enabled: bool = True,
    policy_allowed_paths: list[str] | None = None,
    policy_max_changed_files: int = 4,
    required_review: bool = False,
) -> Path:
    path.mkdir()
    _git(path, "init")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "Vega Test")
    (path / "src").mkdir()
    (path / "tests").mkdir()
    (path / "src" / "example.py").write_text(
        "def value():\n    return 1\n",
        encoding="utf-8",
    )
    (path / "tests" / "test_example.py").write_text(
        "from src.example import value\n\n\ndef test_value():\n    assert value() == 1\n",
        encoding="utf-8",
    )
    allowed_paths = policy_allowed_paths or ["src/**", "tests/**"]
    required_reviews = (
        [
            "  required_reviews:",
            "    - id: sensitive",
            "      label: 敏感逻辑",
            "      paths:",
            "        - src/example.py",
        ]
        if required_review
        else ["  required_reviews: []"]
    )
    config_lines = [
        "version: 1",
        "verification:",
        "  commands:",
        "    - python -m pytest -q",
        "  max_commands: 2",
        "scope:",
        "  allowed_paths:",
        "    - src/**",
        "    - tests/**",
        "  forbidden_paths: []",
        "risk:",
        *required_reviews,
        "budget:",
        "  max_changed_files: 4",
        "approval:",
        "  bounded:",
        f"    enabled: {str(policy_enabled).lower()}",
        "    policy_id: low-risk-v1",
        "    allowed_paths:",
        *[f"      - {item}" for item in allowed_paths],
        f"    max_changed_files: {policy_max_changed_files}",
        "    max_work_items: 2",
        "    max_repair_rounds: 1",
        "    max_auto_replans: 0",
    ]
    (path / ".vega.yaml").write_text(
        "\n".join(config_lines) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(path, "add", ".")
    _git(path, "commit", "-m", "初始化测试仓库")
    return path


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


def test_bounded_baseline_preserves_old_digest_and_requires_frozen_check(tmp_path: Path) -> None:
    from vega.approval_policy_config import bounded_approval_policy_digest
    from vega.project_config import load_project_config

    repo = _repo(tmp_path / "repo")
    old = bounded_approval_policy_digest(load_project_config(repo))
    assert old == "6d2b25939390330d7f2b94e736900e4279b946aa7beab97961faf0caf9b10b7d"
    config = repo / ".vega.yaml"
    with config.open("a", encoding="utf-8") as out:
        out.write("    baseline_check: python -m pytest missing.py\n")
    assert bounded_approval_policy_digest(load_project_config(repo)) != old
    _git(repo, "commit", "-am", "未登记专项")
    runtime = SupervisorAgentRuntime(tmp_path)
    run = runtime.start_change(repo, contract=_contract(), execution_plan=_execution_plan())
    assert runtime.approve_bounded(run.run_dir.name).state.phase == "awaiting_approval"


def test_green_baseline_is_not_reproduction_and_cannot_be_replayed(tmp_path: Path) -> None:
    from vega.agent_environment_preparation import baseline_material, prepare_change_environment
    from vega.agent_runtime_support import bound_repo, load_agent_bundle_with_context

    repo = _repo(tmp_path / "repo")
    command = ("python -I -B -m pytest --rootdir=. --confcutdir=. -p no:cacheprovider -o pythonpath=. "
               "--junitxml={{vega_verification_temp}}/cases.xml tests/test_example.py::test_value")
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / ".gitignore").write_text("/.tmp/vega-verification/\n")
    config = repo / ".vega.yaml"
    config.write_text(config.read_text().replace("python -m pytest -q", command)
                      + f"    baseline_check: {command}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "登记保持项")
    contract, plan = _contract(), _execution_plan()
    contract.required_verification = [command]
    plan.work_items[0].verification = [command]
    runtime = SupervisorAgentRuntime(tmp_path)
    blocked = runtime.start_change(repo, contract=contract, execution_plan=plan)
    assert runtime.approve_bounded(blocked.run_dir.name).state.phase == "awaiting_approval"
    plan.work_items[0].likely_files = contract.authority_envelope.allowed_paths = ["src/example.py"]
    run = runtime.start_change(repo, contract=contract, execution_plan=plan).run_dir
    assert runtime.approve_bounded(run.name).state.phase == "ready"
    assert prepare_change_environment(tmp_path, run.name) is None
    _, state, _, _, context = load_agent_bundle_with_context(tmp_path, run.name)
    assert "保持项或未复现" in baseline_material(run, state, context)
    [execution] = run.glob("executions/environment-prepare/*/*/execution.json")
    [result] = (run / "environment-preparations").glob("*.json")
    for path in (execution, result, bound_repo(run) / ".vega.yaml"):
        original = path.read_bytes()
        path.unlink()
        with pytest.raises(ValueError):
            prepare_change_environment(tmp_path, run.name)
        assert not path.exists()
        path.write_bytes(original)
    result.write_text("{}")
    with pytest.raises(ValueError, match="禁止重放"):
        prepare_change_environment(tmp_path, run.name)
