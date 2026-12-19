from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vega.agent_approval_policy import evaluate_bounded_approval
from vega.agent_change_run import project_agent_plan
from vega.agent_change_contract import (
    ChangeAuthorityEnvelope,
    ChangeSideEffectPolicy,
    ExecutionWorkItem,
)
from vega.agent_contract_compiler import (
    compile_planning_proposal,
    render_plan_card,
)
from vega.agent_planning import (
    PlanningContractProposal,
    PlanningExecutionPlan,
    PlanningObservedFact,
    PlanningProposal,
    PlanningSourceRef,
    render_planning_proposal,
)
from vega.agent_planning_runtime import PlanningProposalRunner
from vega.agent_runtime_support import load_agent_bundle, validate_dispatch_artifacts
from vega.agent_runtime import SupervisorAgentRuntime
from vega.agent_task_card import load_task_card
from vega.approval_policy_config import BoundedApprovalConfig
from vega.cli_entrypoint import app
from vega.project_config import load_project_config
from vega.runner import RunnerResult
from vega.run_status import run_status_payload


@pytest.mark.parametrize(("runtime_ignore", "goal_length", "echo_goal", "verification_retries"), [
    pytest.param(".tmp/", None, False, 1, id="short-binding"),
    pytest.param(".tmp/vega-verification/", None, True, 0, id="short-exact-echo"),
    pytest.param(".tmp/", 16_384, False, 2, id="long-goal"),
])
def test_contract_compiler_enters_existing_approval_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runtime_ignore: str,
    goal_length: int | None,
    echo_goal: bool,
    verification_retries: int,
) -> None:
    repo = _repo(tmp_path / "repo")
    (repo / ".gitignore").write_text(runtime_ignore + "\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "测试：登记运行目录")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = SupervisorAgentRuntime(workspace)
    goal = "修复示例函数\r\n保留接口\n补充验证"
    final_acceptance = "空输入保持原行为"
    if goal_length is not None:
        tail = f"\r\n最后验收：{final_acceptance}"
        goal += "。" * (goal_length - len(goal) - len(tail)) + tail
    started = runtime.start_planning(repo, goal=goal)
    proposal = _proposal(repo, task_id=started.state.task_id, goal="让示例函数返回 2")
    proposal.user_goal = goal
    proposal.contract_proposal.non_goals = ["用户要求保留接口，不改签名"]
    check = "核实另一入口是否复用同一实现"
    proposal.execution_plan.work_items[0].risk_notes = [check]
    proposal.contract_proposal.authority_envelope.max_verification_retries = verification_retries
    proposal.contract_proposal.goal = "让示例函数返回 2\r\n保持接口\n验证结果"
    if goal_length is not None:
        proposal.contract_proposal.acceptance.append(final_acceptance)
    output = proposal.model_dump(mode="json")
    binding = _goal_binding(goal)
    output["user_goal"] = goal if echo_goal else binding
    planner = _StaticRunner(json.dumps(output))
    published = PlanningProposalRunner(
        workspace, runner=planner,
    ).run(started.run_dir.name, timeout_seconds=60)

    assert goal in planner.prompt
    assert "max_verification_retries=1" in planner.prompt
    assert all(part in planner.prompt for part in ("max_review_rounds", "N+1", "N+2", "补验"))
    saved = PlanningProposal.model_validate_json((published.run_dir / "planning-proposal.json").read_bytes())
    assert saved.user_goal == goal
    goal_schema = PlanningProposal.model_json_schema()["properties"]["user_goal"]
    assert goal_schema["maxLength"] == 16_384
    assert "固定填写" in goal_schema["description"] and "sha256" in goal_schema["description"]
    assert f"user_goal 固定填写 `{binding}`" in planner.prompt
    assert "task_id、user_goal 和 source_revision 是任务身份字段" not in planner.prompt
    report_path = published.run_dir / "planning-proposal.md"
    report = report_path.read_bytes()
    rendered = render_planning_proposal(proposal)
    assert report == rendered.replace("\n", os.linesep).encode("utf-8")
    if goal_length is not None:
        foreign_separator = "\r\n" if os.linesep == "\n" else "\n"
        report_path.write_bytes(rendered.replace("\r\n", "\n").replace("\n", foreign_separator).encode("utf-8"))
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(
        "vega.agent_change_driver.ensure_change_provider_ready",
        lambda *_args, **_kwargs: pytest.fail(
            "已有 Proposal 的确定性编译不应要求 Provider 可用"
        ),
    )
    result = CliRunner().invoke(
        app,
        ["change", "--run", published.run_dir.name, "--timeout", "60", "--worker-permissions", "ask"],
    )
    assert result.exit_code == 2, result.output
    run_dir, state, plan, _ = load_agent_bundle(
        workspace,
        published.run_dir.name,
    )

    assert state.phase == "awaiting_approval"
    assert state.contract_revision == 1
    assert state.execution_plan_revision == 1
    assert state.active_child_run is None
    contract = json.loads(
        (run_dir / "change-contract.json").read_text(encoding="utf-8")
    )
    execution_plan = json.loads(
        (run_dir / "execution-plan.json").read_text(encoding="utf-8")
    )
    assert contract["approved"] is False
    assert contract["authority_envelope"]["max_verification_retries"] == verification_retries
    assert contract["acceptance"] == proposal.contract_proposal.acceptance
    assert contract["non_goals"] == proposal.contract_proposal.non_goals
    assert execution_plan["work_items"][0]["risk_notes"] == [check]
    assert contract["required_verification"] == ["python -m pytest -q"]
    assert contract["authority_envelope"]["allowed_paths"] == [
        "src/example.py",
        "tests/test_example.py",
    ]
    assert execution_plan["observed_facts"] == ["示例函数当前返回 1"]
    assert execution_plan["hypotheses"] == ["返回值与预期不一致"]
    assert execution_plan["unresolved_decisions"] == []
    plan_card_path = run_dir / "plan-card.md"
    plan_card = plan_card_path.read_text(encoding="utf-8")
    assert f"原始要求：{goal}".replace("\n", os.linesep).encode("utf-8") in plan_card_path.read_bytes()
    assert "建议合同目标：让示例函数返回 2" in plan_card
    assert "## 不做的事" in plan_card
    assert "## 副作用授权" in plan_card
    assert "人工批准前不会启动 Worker" in plan_card
    assert plan.user_goal == proposal.contract_proposal.goal

    approved = runtime.approve(run_dir.name)

    assert approved.state.phase == "ready"
    assert approved.state.approved_contract_digest is not None
    assert run_status_payload(workspace, run_dir.name)["agent_phase"] == "ready"

    dispatch = validate_dispatch_artifacts(run_dir, approved.state, approved.plan)
    assert proposal.contract_proposal.goal in dispatch and "不改签名" in dispatch
    assert dispatch.count(check) == 1 and check not in approved.plan.success_conditions
    brief = run_dir / "task-brief.md"
    brief.write_bytes(brief.read_bytes().replace(b"\n", b"\r\n", 1))
    with pytest.raises(ValueError, match="Task Brief 与当前 Plan"):
        validate_dispatch_artifacts(run_dir, approved.state, approved.plan)


def test_compiler_rejects_report_newline_change(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = SupervisorAgentRuntime(workspace)
    started = runtime.start_planning(repo, goal="修复示例函数")
    proposal = _proposal_for_run(started.run_dir)
    published = PlanningProposalRunner(
        workspace, runner=_StaticRunner(proposal.model_dump_json()),
    ).run(started.run_dir.name, timeout_seconds=60)
    report = published.run_dir / "planning-proposal.md"
    report.write_bytes(report.read_bytes().replace(b"\n", b"\n\n", 1))

    result = runtime.compile_planning(published.run_dir.name)

    assert result.state.phase == "needs_human"
    assert "报告与结构化 Artifact 不一致" in runtime.status(result.run_dir.name)
    assert not (result.run_dir / "change-contract.json").exists()


@pytest.mark.parametrize("changed", ["acceptance", "json_newlines", "json_spaces", "goal_newlines"])
def test_compiler_rejects_edit_to_published_proposal(tmp_path: Path, changed: str) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    runtime = SupervisorAgentRuntime(workspace)
    goal = "修复示例函数\r\n保留接口"
    started = runtime.start_planning(repo, goal=goal)
    proposal = _proposal_for_run(started.run_dir)
    acceptance = "返回值为 2\r\n保留空输入行为"
    proposal.contract_proposal.acceptance = [acceptance]
    output = proposal.model_dump(mode="json")
    output["user_goal"] = _goal_binding(goal)
    published = PlanningProposalRunner(workspace, runner=_StaticRunner(json.dumps(output))).run(
        started.run_dir.name, timeout_seconds=60,
    )
    artifact = published.run_dir / "planning-proposal.json"
    payload = json.loads(artifact.read_bytes())
    if changed == "goal_newlines":
        payload["user_goal"] = goal.replace("\r\n", "\n")
    else:
        payload["contract_proposal"]["acceptance"] = [{
            "acceptance": "改为返回 3",
            "json_newlines": acceptance.replace("\r\n", "\n"),
            "json_spaces": acceptance + " ",
        }[changed]]
    artifact.write_text(json.dumps(payload), encoding="utf-8")

    result = runtime.compile_planning(published.run_dir.name)

    assert result.state.phase == "needs_human"
    assert "内容摘要不一致" in runtime.status(result.run_dir.name)
    assert not (result.run_dir / "change-contract.json").exists()


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ("unknown_verification", "未在 `.vega.yaml` 登记"),
        ("verification_budget", "将执行 2 条命令"),
        ("proposal_revision", "初始 Planning Proposal 必须为 1"),
        ("glob_likely_file", "必须列出具体文件"),
        ("outside_scope", "越出项目允许范围"),
    ],
)
def test_contract_compiler_rejects_untrusted_proposal_fields(
    tmp_path: Path,
    mutation: str,
    expected: str,
) -> None:
    repo = _repo(tmp_path / "repo", include_database_risk=True)
    proposal = _proposal(repo, task_id="task-1", goal="修复示例函数")
    config = load_project_config(
        repo,
        tracked_only=True,
        tracked_revision=proposal.source_revision,
    )
    if mutation == "unknown_verification":
        proposal.contract_proposal.verification_suggestions = [
            "python unknown_check.py"
        ]
    elif mutation == "verification_budget":
        proposal.execution_plan.work_items[0].verification = [
            "python -m compileall -q src"
        ]
        config.verification.commands = [
            "python -m pytest -q",
            "python -m compileall -q src",
        ]
        config.verification.max_commands = 1
    elif mutation == "proposal_revision":
        proposal.proposal_revision = 2
    elif mutation == "glob_likely_file":
        proposal.execution_plan.work_items[0].likely_files = ["src/**"]
    elif mutation == "outside_scope":
        proposal.contract_proposal.authority_envelope.allowed_paths.append(
            "docs/**"
        )
        proposal.execution_plan.work_items[0].likely_files.append(
            "docs/guide.md"
        )
    with pytest.raises(ValueError, match=expected):
        compile_planning_proposal(
            repo,
            proposal,
            config,
        )


def test_verification_budget_matches_final_work_item_projection(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    proposal = _proposal(repo, task_id="task-1", goal="修复示例函数")
    config = load_project_config(repo, tracked_only=True, tracked_revision=proposal.source_revision)
    required = proposal.contract_proposal.verification_suggestions[0]
    local, extra = "python -m compileall -q src", "git diff --check"
    config.verification.commands = [required, local, extra]
    config.verification.max_commands = 3
    config.approval.bounded = BoundedApprovalConfig(
        enabled=True, policy_id="low-risk", allowed_paths=["src/**", "tests/**"],
        max_changed_files=3, max_work_items=3, max_repair_rounds=3, max_auto_replans=1,
    )
    first = proposal.execution_plan.work_items[0]
    first.verification = [local]
    proposal.execution_plan.work_items.extend([
        first.model_copy(update={"work_item_id": "WI-02", "verification": []}),
        first.model_copy(update={"work_item_id": "WI-03"}),
    ])
    proposal.execution_plan.additional_check_suggestions = [required, extra, local]
    compiled = compile_planning_proposal(repo, proposal, config)
    plan = project_agent_plan(compiled.contract, compiled.execution_plan)
    assert [item.verification for item in plan.work_items] == [[local], [required], [local, required, extra]]

    def eligibility():
        return evaluate_bounded_approval(
            repo, compiled.contract, compiled.execution_plan, config, policy_revision=proposal.source_revision,
        )

    assert eligibility().eligible
    config.verification.max_commands = 2
    with pytest.raises(ValueError, match="WI-03 将执行 3 条命令"):
        compile_planning_proposal(repo, proposal, config)
    assert eligibility().reasons == ("WI-03 的验证命令超过项目 max_commands",)


def test_contract_compiler_derives_registered_risk_ids_from_candidate_files(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo", include_database_risk=True)
    proposal = _proposal(repo, task_id="task-1", goal="修复示例函数")
    proposal.contract_proposal.authorized_risk_reviews = [
        "数据库迁移与并发风险"
    ]
    proposal.contract_proposal.authority_envelope.allowed_paths.append(
        "src/db/**"
    )
    proposal.execution_plan.work_items[0].likely_files.append(
        "src/db/schema.py"
    )
    config = load_project_config(
        repo,
        tracked_only=True,
        tracked_revision=proposal.source_revision,
    )

    compiled = compile_planning_proposal(repo, proposal, config)

    assert compiled.contract.authorized_risk_reviews == ["database"]
    assert compiled.risk_hits == (
        ("database", "数据库", ("src/db/schema.py",)),
    )
    plan_card = render_plan_card(proposal, compiled)
    assert "Planner 风险提示（仅供人工阅读，不作为机器风险 ID）" in plan_card
    assert "数据库迁移与并发风险" in plan_card
    assert "范围内风险返修：不允许" in plan_card
    assert "最终高风险交付仍需人工确认" in plan_card
    compiled.contract.allow_pending_risk_repair = True
    assert "范围内风险返修：允许" in render_plan_card(proposal, compiled)


def test_contract_compiler_fails_closed_when_source_revision_drifts(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = SupervisorAgentRuntime(workspace)
    started = runtime.start_planning(repo, goal="修复示例函数")
    proposal = _proposal_for_run(started.run_dir)
    published = PlanningProposalRunner(
        workspace,
        runner=_StaticRunner(proposal.model_dump_json()),
    ).run(started.run_dir.name, timeout_seconds=60)
    request_path = published.run_dir / "planning-request.json"
    request = json.loads(request_path.read_text(encoding="utf-8"))
    request["source_revision"] = "0" * 40
    request_path.write_text(
        json.dumps(request, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    result = runtime.compile_planning(published.run_dir.name)

    assert result.state.phase == "needs_human"
    assert result.state.active_child_run is None
    assert not (result.run_dir / "change-contract.json").exists()
    assert "source_revision" in (
        result.run_dir / "status-card.md"
    ).read_text(encoding="utf-8")


@pytest.mark.parametrize("long_goal", [False, True], ids=["short", "long-exact-echo"])
def test_resumed_planning_proposal_compiles_on_another_checkout(
    tmp_path: Path, long_goal: bool,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = SupervisorAgentRuntime(workspace)
    goal = "修复示例函数"
    if long_goal:
        goal += "\r\n保留接口\n"
        tail = "\r\n验收：空输入保持原行为"
        goal += "。" * (16_384 - len(goal) - len(tail)) + tail
    started = runtime.start_planning(repo, goal=goal)
    proposal = _proposal(repo, task_id=started.state.task_id, goal="修复示例函数")
    proposal.user_goal = goal
    published = PlanningProposalRunner(
        workspace,
        runner=_StaticRunner(proposal.model_dump_json()),
    ).run(started.run_dir.name, timeout_seconds=60)
    assert (published.run_dir / "planning-proposal.json").is_file()
    handoff = runtime.handoff(published.run_dir.name, reason="换机继续编译")
    card = load_task_card(handoff.task_card_path)
    assert card.planning_run is not None
    assert card.plan.user_goal == card.planning_run.proposal.user_goal == goal
    metadata = json.loads(
        (published.run_dir / "agent-run.json").read_text(encoding="utf-8")
    )
    managed_repo = Path(metadata["repo_path"])
    task_path = handoff.task_card_path.relative_to(managed_repo).as_posix()
    _git(managed_repo, "add", task_path)
    _git(managed_repo, "commit", "-m", "测试：提交 Planning Handoff")

    clone = tmp_path / "clone"
    _git(
        tmp_path,
        "clone",
        "--branch",
        card.branch,
        str(repo),
        str(clone),
    )
    next_workspace = tmp_path / "next-workspace"
    next_workspace.mkdir()
    next_runtime = SupervisorAgentRuntime(next_workspace)
    restored = next_runtime.resume_task_card(clone)

    compiled = next_runtime.compile_planning(restored.run_dir.name)

    assert compiled.state.phase == "awaiting_approval"
    plan_card = (compiled.run_dir / "plan-card.md").read_bytes()
    assert f"原始要求：{goal}".replace("\n", os.linesep).encode("utf-8") in plan_card
    assert compiled.plan.user_goal == proposal.contract_proposal.goal
    assert not compiled.plan.approved
    assert compiled.state.accepted_checkpoint_sha != proposal.source_revision


def test_compiler_rejection_can_handoff_without_contract(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = SupervisorAgentRuntime(workspace)
    started = runtime.start_planning(repo, goal="修复示例函数")
    proposal = _proposal_for_run(started.run_dir)
    proposal.contract_proposal.verification_suggestions = [
        "python unknown_check.py"
    ]
    published = PlanningProposalRunner(
        workspace,
        runner=_StaticRunner(proposal.model_dump_json()),
    ).run(started.run_dir.name, timeout_seconds=60)
    blocked = runtime.compile_planning(published.run_dir.name)

    assert blocked.state.phase == "needs_human"
    assert not (blocked.run_dir / "change-contract.json").exists()

    handoff = runtime.handoff(blocked.run_dir.name, reason="换机检查编译拒绝")
    card = load_task_card(handoff.task_card_path)
    metadata = json.loads(
        (blocked.run_dir / "agent-run.json").read_text(encoding="utf-8")
    )
    managed_repo = Path(metadata["repo_path"])
    task_path = handoff.task_card_path.relative_to(managed_repo).as_posix()
    _git(managed_repo, "add", task_path)
    _git(managed_repo, "commit", "-m", "测试：提交编译拒绝交接")

    clone = tmp_path / "clone"
    _git(
        tmp_path,
        "clone",
        "--branch",
        card.branch,
        str(repo),
        str(clone),
    )
    next_workspace = tmp_path / "next-workspace"
    next_workspace.mkdir()
    restored = SupervisorAgentRuntime(next_workspace).resume_task_card(clone)

    assert restored.state.phase == "needs_human"
    assert restored.state.contract_revision is None
    assert not (restored.run_dir / "change-contract.json").exists()


def test_compiler_freezes_explicit_preparation_in_approval_material(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    proposal = _proposal(repo, task_id="prepare-contract", goal="修复示例")
    config = load_project_config(repo)
    config.verification.prepare_commands = ["python prepare.py"]
    compiled = compile_planning_proposal(repo, proposal, config)
    assert compiled.contract.prepare_commands == ["python prepare.py"]
    assert "python prepare.py" in render_plan_card(proposal, compiled)
    without_preparation = compiled.contract.model_copy(update={"prepare_commands": []})
    assert compiled.contract.expected_approval_digest() != without_preparation.expected_approval_digest()


class _StaticRunner:
    def __init__(self, output: str) -> None:
        self.output = output

    def run(
        self,
        prompt: str,
        repo_path: Path,
        *,
        sandbox: str,
        timeout_seconds: int,
        execution_context=None,
    ) -> RunnerResult:
        assert prompt
        self.prompt = prompt
        assert repo_path.is_dir()
        assert sandbox == "read-only"
        assert timeout_seconds == 60
        return RunnerResult(status="success", output=self.output)


def _goal_binding(goal: str) -> str:
    return "sha256:" + hashlib.sha256(goal.encode("utf-8")).hexdigest()


def _proposal_for_run(run_dir: Path) -> PlanningProposal:
    request = json.loads(
        (run_dir / "planning-request.json").read_text(encoding="utf-8")
    )
    metadata = json.loads(
        (run_dir / "agent-run.json").read_text(encoding="utf-8")
    )
    return _proposal(
        Path(metadata["repo_path"]),
        task_id=request["task_id"],
        goal=request["user_goal"],
    )


def _proposal(repo: Path, *, task_id: str, goal: str) -> PlanningProposal:
    return PlanningProposal(
        task_id=task_id,
        user_goal=goal,
        source_revision=_git(repo, "rev-parse", "HEAD"),
        observed_facts=[
            PlanningObservedFact(
                statement="示例函数当前返回 1",
                refs=[
                    PlanningSourceRef(
                        kind="symbol",
                        path="src/example.py",
                        line_start=1,
                        line_end=2,
                        symbol="value",
                        summary="当前实现",
                    )
                ],
            )
        ],
        hypotheses=["返回值与预期不一致"],
        unresolved_questions=[],
        contract_proposal=PlanningContractProposal(
            goal=goal,
            acceptance=["示例函数返回 2"],
            non_goals=["不修改无关模块"],
            side_effect_policy=ChangeSideEffectPolicy(),
            verification_suggestions=["python -m pytest -q"],
            authority_envelope=ChangeAuthorityEnvelope(
                allowed_paths=["src/**", "tests/**"],
                forbidden_paths=[],
                max_changed_files=3,
            ),
        ),
        execution_plan=PlanningExecutionPlan(
            work_items=[
                ExecutionWorkItem(
                    work_item_id="WI-01",
                    objective="修复示例函数并补回归测试",
                    likely_files=[
                        "src/example.py",
                        "tests/test_example.py",
                    ],
                    verification=["python -m pytest -q"],
                )
            ],
            implementation_strategy=["先复现，再做最小修复"],
        ),
    )


def _repo(path: Path, *, include_database_risk: bool = False) -> Path:
    path.mkdir()
    _git(path, "init")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "Vega Test")
    (path / "src").mkdir()
    (path / "src" / "db").mkdir()
    (path / "tests").mkdir()
    (path / "src" / "example.py").write_text(
        "def value():\n    return 1\n",
        encoding="utf-8",
    )
    (path / "src" / "db" / "schema.py").write_text(
        "SCHEMA = 1\n",
        encoding="utf-8",
    )
    (path / "tests" / "test_example.py").write_text(
        "from src.example import value\n\n\ndef test_value():\n    assert value() == 1\n",
        encoding="utf-8",
    )
    required_reviews = (
        """
  required_reviews:
    - id: database
      label: 数据库
      paths:
        - src/db/**
"""
        if include_database_risk
        else "  required_reviews: []\n"
    )
    (path / ".vega.yaml").write_text(
        (
            "version: 1\n"
            "verification:\n"
            "  commands:\n"
            "    - python -m pytest -q\n"
            "  max_commands: 2\n"
            "scope:\n"
            "  allowed_paths:\n"
            "    - src/**\n"
            "    - tests/**\n"
            "  forbidden_paths: []\n"
            "risk:\n"
            f"{required_reviews}"
            "budget:\n"
            "  max_changed_files: 4\n"
        ),
        encoding="utf-8",
    )
    _git(path, "add", ".")
    _git(path, "commit", "-m", "init")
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


@pytest.mark.parametrize(("case", "message"), [
    ("wrong_digest", "用户原始目标"),
    ("truncated_goal", "用户原始目标"),
    ("rewritten_goal", "用户原始目标"),
    ("goal_newlines", "用户原始目标"),
    ("padded_goal", "用户原始目标"),
    ("padded_digest", "用户原始目标"),
    ("task_id", "其他 task_id"),
    ("source_revision", "source_revision 已漂移"),
    ("contract_goal", "4000"),
])
def test_planning_rejects_invalid_output(
    tmp_path: Path, case: str, message: str,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    runtime = SupervisorAgentRuntime(workspace)
    goal = "保留完整要求\r\n正常场景\n保留接口"
    if case == "truncated_goal":
        goal += "内容" * 2200
    started = runtime.start_planning(repo, goal=goal)
    payload = _proposal(repo, task_id=started.state.task_id, goal="修复示例函数").model_dump(mode="json")
    payload["user_goal"] = {
        "wrong_digest": _goal_binding(goal + "不同目标"),
        "truncated_goal": goal[:4000],
        "rewritten_goal": goal.replace("完整", "部分", 1),
        "goal_newlines": goal.replace("\r\n", "\n"),
        "padded_goal": f" {goal} ",
        "padded_digest": _goal_binding(goal) + " ",
    }.get(case, _goal_binding(goal))
    if case == "task_id":
        payload["task_id"] = "different-task"
    elif case == "source_revision":
        payload["source_revision"] = "0" * 40
    elif case == "contract_goal":
        payload["contract_proposal"]["goal"] = "长" * 4001

    result = PlanningProposalRunner(
        workspace, runner=_StaticRunner(json.dumps(payload)),
    ).run(started.run_dir.name, timeout_seconds=60)

    assert result.state.phase == "planning"
    assert message in runtime.status(result.run_dir.name)
    assert not (result.run_dir / "planning-proposal.json").exists()
    assert not (result.run_dir / "change-contract.json").exists()


@pytest.mark.parametrize("command", ["start", "change"])
def test_cli_rejects_overlong_goal_before_creating_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str,
) -> None:
    repo = _repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    before = _git(repo, "worktree", "list", "--porcelain")
    goal = "不应回显的输入" + "长" * (16_385 - len("不应回显的输入"))
    args = ["start", "--repo", str(repo), "--text", goal] if command == "start" else ["change", goal, "--json"]

    result = CliRunner().invoke(app, args)

    assert result.exit_code != 0
    assert _git(repo, "worktree", "list", "--porcelain") == before
    assert not (repo / "runs").exists()
    assert not (tmp_path / ".vega-worktrees").exists()
    assert "自然语言目标不能超过 16384 个字符" in result.output
    assert "不应回显的输入" not in result.output
