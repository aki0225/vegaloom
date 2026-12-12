from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vega.agent_contract import canonical_digest
from vega.agent_change_contract import (
    ChangeAuthorityEnvelope,
    ChangeSideEffectPolicy,
    ExecutionWorkItem,
)
from vega.agent_planning import (
    PlanningContractProposal,
    PlanningExecutionPlan,
    PlanningObservedFact,
    PlanningProposal,
    PlanningSourceRef,
    parse_planning_proposal_output,
    render_planning_proposal,
    validate_planning_proposal,
)
from vega.agent_planning_execution import build_planning_prompt
from vega.agent_planning_runtime import PlanningProposalRunner
from vega.agent_recovery import SupervisorAgentRecovery
from vega.agent_runtime import SupervisorAgentRuntime
from vega.agent_task_card import load_task_card
from vega.cli_entrypoint import app
from vega.execution_control import ExecutionController, run_owned_process
from vega.runner import RunnerResult


def test_planning_prompt_requires_exact_registered_verification_commands() -> None:
    prompt = build_planning_prompt(
        task_id="task-1",
        user_goal="修复示例函数",
        source_revision="a" * 40,
        project_context=(
            "## 显式验证命令\n\n"
            "- `python -m pytest -q`\n"
            "- `git diff --check`\n"
        ),
    )

    assert "本轮只读调查" in prompt and "批准后实施的实际约束，不得把本轮限制写入合同" in prompt
    assert "contract_proposal.non_goals 只列明确排除的实施范围" in prompt
    assert "保留实际只读要求" in prompt and "目标、非目标、验收与工作项" in prompt
    assert "无法消解的冲突" in prompt
    assert "task_id、user_goal 和 source_revision 是任务身份字段" in prompt
    assert "proposal_revision 固定填写 1" in prompt
    assert "只能逐字复制下方“显式验证命令”" in prompt
    assert "中间项未列局部验证时回退到合同验证" in prompt
    assert "末项合并局部、合同和附加验证" in prompt
    assert "仅修改本项 likely_files 就能独立通过" in prompt
    assert "同一验收必须一起完成的修改合为一项" in prompt
    assert "可独立验证的变更可分开" in prompt
    assert "不得删减或弱化验证" in prompt
    assert "保留用户明确的算法、不变量和验收标准" in prompt
    assert "无法确认的业务取舍" in prompt
    assert "不能伪装成验证命令" in prompt
    assert "不会从自然语言中猜测或提取命令" in prompt
    assert "max_review_rounds 至少应为 N+1" in prompt
    assert "unresolved_questions 只填写会阻止合同成立" in prompt
    assert "不能仅因尚未验证就阻止批准" in prompt
    assert "kind=command 时 command 必须逐字填写" in prompt
    assert "无定位行号时 path、line_start、line_end 填 null" in prompt
    assert "只填写在固定 revision 中核实过的行号，未核实时 line_start、line_end 填 null" in prompt


def test_planning_output_discards_invalid_optional_source_ref(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    payload = _proposal(
        repo,
        task_id="task-1",
        goal="修复示例函数",
    ).model_dump(mode="json")
    payload["observed_facts"].insert(
        0,
        {
            "statement": "当前工作区无未提交修改",
            "refs": [
                {
                    "kind": "command",
                    "path": None,
                    "line_start": None,
                    "line_end": None,
                    "symbol": None,
                    "command": None,
                    "summary": "只保留了结果，没有保留实际命令",
                }
            ],
        },
    )

    proposal, dropped_refs = parse_planning_proposal_output(
        json.dumps(payload, ensure_ascii=False)
    )

    assert dropped_refs == 1
    assert [fact.statement for fact in proposal.observed_facts] == [
        "示例函数当前返回 1"
    ]


def test_planning_proposal_binds_source_refs_to_fixed_revision(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    proposal = _proposal(repo, task_id="task-1", goal="修复示例函数")

    validate_planning_proposal(
        repo,
        proposal,
        task_id="task-1",
        user_goal="修复示例函数",
        source_revision=_git(repo, "rev-parse", "HEAD"),
    )
    test_ref = PlanningSourceRef(
        kind="test",
        path="tests/test_service.py",
        symbol="test_handles_blank_name",
        summary="测试函数直接覆盖目标行为",
    )
    assert test_ref.symbol == "test_handles_blank_name"
    normalized_goal = proposal.model_copy(deep=True)
    normalized_goal.contract_proposal.goal = "修复函数行为"
    validate_planning_proposal(
        repo,
        normalized_goal,
        task_id="task-1",
        user_goal="修复示例函数",
        source_revision=_git(repo, "rev-parse", "HEAD"),
    )

    stale = proposal.model_copy(deep=True)
    stale.observed_facts[0].refs[0].line_end = 99
    with pytest.raises(ValueError, match="行号越过文件范围"):
        validate_planning_proposal(
            repo,
            stale,
            task_id="task-1",
            user_goal="修复示例函数",
            source_revision=_git(repo, "rev-parse", "HEAD"),
        )


def test_agent_start_text_creates_clean_planning_change_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    source_head = _git(repo, "rev-parse", "HEAD")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)

    result = CliRunner().invoke(
        app,
        ["start", "--repo", str(repo), "--text", "修复示例函数"],
    )

    assert result.exit_code == 0, result.output
    assert "Planning ChangeRun 已创建" in result.output
    [run_dir] = list((workspace / "runs").iterdir())
    state = json.loads(
        (run_dir / "agent-state.json").read_text(encoding="utf-8")
    )["data"]
    metadata = json.loads(
        (run_dir / "agent-run.json").read_text(encoding="utf-8")
    )
    managed_repo = Path(metadata["repo_path"])
    assert state["phase"] == "planning"
    assert state["run_kind"] == "change"
    assert state["contract_revision"] is None
    assert state["accepted_checkpoint_sha"] == source_head
    assert _git(managed_repo, "status", "--short") == ""
    assert not (run_dir / "change-contract.json").exists()
    assert not (run_dir / "execution-plan.json").exists()


def test_planning_runner_publishes_proposal_without_starting_worker(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = SupervisorAgentRuntime(workspace).start_planning(
        repo,
        goal="修复示例函数",
    )
    proposal = _proposal_for_run(started.run_dir)
    proposal.contract_proposal.non_goals = ["无关模块只读，不修改其代码"]
    fake_secret = "sk-" + "synthetic-token-for-fixture"
    proposal.hypotheses.append(f"测试值 {fake_secret}")

    result = PlanningProposalRunner(
        workspace,
        runner=_StaticRunner(proposal.model_dump_json()),
    ).run(started.run_dir.name, timeout_seconds=60)

    assert result.state.phase == "planning"
    assert result.state.active_child_run is None
    assert result.state.active_candidate_sha is None
    saved = PlanningProposal.model_validate_json((result.run_dir / "planning-proposal.json").read_bytes())
    assert saved.contract_proposal.non_goals == proposal.contract_proposal.non_goals
    raw = json.loads((result.run_dir / "planning-proposal.json").read_bytes())
    assert raw["hypotheses"][-1] == "测试值 [REDACTED]"
    checkpoint = result.run_dir / "checkpoints" / f"{result.state.latest_checkpoint_id}.json"
    assert json.loads(checkpoint.read_bytes())["data"]["planning_proposal_digest"] == canonical_digest(raw)
    assert fake_secret not in (result.run_dir / "planning-proposal.md").read_text(encoding="utf-8")
    assert not (result.run_dir / "change-contract.json").exists()
    status = SupervisorAgentRuntime(workspace).status(result.run_dir.name)
    assert "Planning Proposal 已生成" in status


@pytest.mark.parametrize(("case", "error"), [
    ("mixed", None),
    ("all_out_of_range", "所有事实均失去来源"),
    ("missing", "在 source revision 中不存在"),
    ("sensitive", "拒绝读取敏感路径"),
    ("revision", "source_revision 已漂移"),
    ("identity", "绑定了其他 task_id"),
])
def test_planning_runner_filters_only_out_of_range_source_locations(
    tmp_path: Path, case: str, error: str | None,
) -> None:
    repo = _repo(tmp_path / "repo")
    runtime = SupervisorAgentRuntime(tmp_path)
    started = runtime.start_planning(repo, goal="修复示例函数")
    proposal = _proposal_for_run(started.run_dir)
    fact = proposal.observed_facts[0]
    invalid = fact.refs[0].model_copy(update={"line_end": 99})
    fact.refs.append(invalid)
    proposal.observed_facts.append(PlanningObservedFact(statement="仅有越界来源", refs=[invalid]))
    if case == "all_out_of_range":
        fact.refs.pop(0)
    if case in {"missing", "sensitive"}:
        invalid.path = "missing.py" if case == "missing" else ".env"
    if case == "revision":
        proposal.source_revision = "0" * 40
    if case == "identity":
        proposal.task_id = "different-task"
    events: list[str] = []

    result = PlanningProposalRunner(
        tmp_path, runner=_StaticRunner(proposal.model_dump_json()), event_reporter=events.append,
    ).run(started.run_dir.name, timeout_seconds=60)

    artifact = result.run_dir / "planning-proposal.json"
    drops = [event for event in events if "已忽略" in event]
    if case in {"mixed", "all_out_of_range"}:
        assert drops == ["Planning Proposal 已忽略 2 条来源引用（行号越过固定版本文件范围）"]
    else:
        assert not drops
    if error:
        assert not artifact.exists()
        assert error in (result.run_dir / "status-card.md").read_text(encoding="utf-8")
        return
    saved = PlanningProposal.model_validate_json(artifact.read_bytes())
    assert saved.observed_facts == [fact.model_copy(update={"refs": fact.refs[:1]})]
    assert saved.source_revision == proposal.source_revision
    assert saved.contract_proposal == proposal.contract_proposal
    assert saved.execution_plan == proposal.execution_plan
    assert result.state.active_child_run is None
    assert result.state.contract_revision is None


@pytest.mark.parametrize(("changed", "reason"), [
    ("report", "报告与结构化 Artifact 不一致"),
    ("source_ref", "内容摘要不一致"),
    ("missing_json", "Planning Proposal 无法读取"),
    ("legacy_checkpoint", "缺少内容摘要"),
    ("missing_refs", "发布绑定不完整"),
    ("wrong_checkpoint", ""),
])
def test_planning_runner_rejects_incomplete_published_proposal(
    tmp_path: Path, changed: str, reason: str,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = SupervisorAgentRuntime(workspace).start_planning(
        repo,
        goal="修复示例函数",
    )
    proposal = _proposal_for_run(started.run_dir)
    execution = _CountingRunner(proposal.model_dump_json())
    runner = PlanningProposalRunner(workspace, runner=execution)
    published = runner.run(started.run_dir.name, timeout_seconds=60)
    report = published.run_dir / "planning-proposal.md"
    if changed == "source_ref":
        proposal.observed_facts[0].refs[0].line_end = 99
        (published.run_dir / "planning-proposal.json").write_text(proposal.model_dump_json(), encoding="utf-8")
        report.write_text(render_planning_proposal(proposal), encoding="utf-8")
    elif changed == "report":
        report.write_text("损坏的报告\n", encoding="utf-8")
    elif changed == "missing_json":
        (published.run_dir / "planning-proposal.json").unlink()
    else:
        path = published.run_dir / "checkpoints" / f"{published.state.latest_checkpoint_id}.json"
        envelope = json.loads(path.read_bytes())
        if changed == "legacy_checkpoint":
            envelope["data"].pop("planning_proposal_digest", None)
        elif changed == "missing_refs":
            envelope["data"]["evidence_refs"] = []
        else:
            envelope["data"]["run_id"] = "other-run"
        envelope["digest"] = canonical_digest(envelope["data"])
        path.write_text(json.dumps(envelope), encoding="utf-8")

    if changed == "wrong_checkpoint":
        with pytest.raises(ValueError, match="前序 Checkpoint 与当前 Agent State 不一致"):
            runner.run(started.run_dir.name, timeout_seconds=60)
        assert execution.calls == 1
        return
    result = runner.run(started.run_dir.name, timeout_seconds=60)

    assert execution.calls == 1
    assert result.state.phase == "needs_human"
    assert reason in SupervisorAgentRuntime(workspace).status(result.run_dir.name)


def test_planning_runner_fails_closed_when_read_only_workspace_changes(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = SupervisorAgentRuntime(workspace).start_planning(
        repo,
        goal="修复示例函数",
    )
    proposal = _proposal_for_run(started.run_dir)

    result = PlanningProposalRunner(
        workspace,
        runner=_WritingRunner(proposal.model_dump_json()),
    ).run(started.run_dir.name, timeout_seconds=60)

    assert result.state.phase == "needs_human"
    assert result.state.allowed_actions == ["human"]
    assert not (result.run_dir / "planning-proposal.json").exists()
    status = SupervisorAgentRuntime(workspace).status(result.run_dir.name)
    assert "只读 Planning Turn 改变了 Workspace" in status
    with pytest.raises(ValueError, match="Planning ChangeRun 不能恢复为 ready"):
        SupervisorAgentRecovery(workspace).resume_local(result.run_dir.name)


@pytest.mark.parametrize(
    ("output", "status", "error", "expected"),
    [
        ("{}", "success", None, "Planning Proposal 无效"),
        ("", "timed_out", "Provider timeout", "Provider timeout"),
    ],
)
def test_planning_runner_keeps_retryable_failures_in_planning(
    tmp_path: Path,
    output: str,
    status: str,
    error: str | None,
    expected: str,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = SupervisorAgentRuntime(workspace).start_planning(
        repo,
        goal="修复示例函数",
    )

    result = PlanningProposalRunner(
        workspace,
        runner=_StaticRunner(output, status=status, error=error),
    ).run(
        started.run_dir.name,
        timeout_seconds=60,
    )

    assert result.state.phase == "planning"
    assert not (result.run_dir / "planning-proposal.json").exists()
    status = SupervisorAgentRuntime(workspace).status(result.run_dir.name)
    assert expected in status


def test_planning_stop_terminates_bound_owned_process(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = SupervisorAgentRuntime(workspace).start_planning(
        repo,
        goal="调查一个需要等待的任务",
    )
    holder: dict[str, object] = {}
    runner = _OwnedBlockingRunner()

    def run_planner() -> None:
        holder["result"] = PlanningProposalRunner(
            workspace,
            runner=runner,
        ).run(started.run_dir.name, timeout_seconds=60)

    thread = threading.Thread(target=run_planner, daemon=True)
    thread.start()
    state_path = started.run_dir / "agent-state.json"
    deadline = time.monotonic() + 10
    execution_id = None
    while time.monotonic() < deadline:
        state = json.loads(state_path.read_text(encoding="utf-8"))["data"]
        execution_id = state.get("active_planning_execution_id")
        if execution_id and runner.entered.is_set():
            break
        time.sleep(0.05)
    assert execution_id
    execution_dir = (
        started.run_dir / "executions" / "planning" / execution_id
    )
    reservation = json.loads(
        (execution_dir / "execution.json").read_text(encoding="utf-8")
    )
    assert reservation["status"] == "starting"
    assert reservation["child_pid"] is None

    with pytest.raises(ValueError, match="当前 Planning Turn 仍在运行"):
        PlanningProposalRunner(
            workspace,
            runner=_FailIfCalledRunner(),
        ).run(started.run_dir.name, timeout_seconds=60)
    still_bound = json.loads(state_path.read_text(encoding="utf-8"))["data"]
    assert still_bound["active_planning_execution_id"] == execution_id

    requested = SupervisorAgentRecovery(workspace).stop(
        started.run_dir.name,
        reason="测试主动停止 Planning",
    )

    assert requested.state.active_planning_execution_id == execution_id
    assert (execution_dir / "stop-request.json").is_file()
    runner.release.set()
    thread.join(timeout=15)
    assert not thread.is_alive()
    result = holder["result"]
    assert result.state.phase == "stopped"  # type: ignore[union-attr]
    assert result.state.active_planning_execution_id is None  # type: ignore[union-attr]


def test_planning_stop_discards_racing_success_result(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = SupervisorAgentRuntime(workspace).start_planning(
        repo,
        goal="调查一个很快结束的任务",
    )
    proposal = _proposal_for_run(started.run_dir)
    runner = _BlockingSuccessRunner(proposal.model_dump_json())
    holder: dict[str, object] = {}

    def run_planner() -> None:
        holder["result"] = PlanningProposalRunner(
            workspace,
            runner=runner,
        ).run(started.run_dir.name, timeout_seconds=60)

    thread = threading.Thread(target=run_planner, daemon=True)
    thread.start()
    assert runner.entered.wait(timeout=10)
    requested = SupervisorAgentRecovery(workspace).stop(
        started.run_dir.name,
        reason="成功结果发布前停止 Planning",
    )
    assert requested.state.active_planning_execution_id is not None

    runner.release.set()
    thread.join(timeout=15)
    assert not thread.is_alive()
    result = holder["result"]
    assert result.state.phase == "stopped"  # type: ignore[union-attr]
    assert not (result.run_dir / "planning-proposal.json").exists()  # type: ignore[union-attr]


def test_planning_rejects_success_while_bound_process_is_still_alive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = SupervisorAgentRuntime(workspace).start_planning(
        repo,
        goal="调查一个返回过早的 Provider",
    )
    proposal = _proposal_for_run(started.run_dir)
    runner = _LeakingSuccessRunner(proposal.model_dump_json())

    try:
        result = PlanningProposalRunner(
            workspace,
            runner=runner,
        ).run(started.run_dir.name, timeout_seconds=60)

        assert result.state.phase == "needs_human"
        assert result.state.active_planning_execution_id is not None
        assert not (result.run_dir / "planning-proposal.json").exists()
        assert "Planning execution 终态无法确认" in (
            result.run_dir / "status-card.md"
        ).read_text(encoding="utf-8")
    finally:
        runner.close()

    execution_id = result.state.active_planning_execution_id
    assert execution_id is not None
    execution_path = (
        started.run_dir
        / "executions"
        / "planning"
        / execution_id
        / "execution.json"
    )
    execution = json.loads(execution_path.read_text(encoding="utf-8"))
    # CliRunner 与原调用共用 pytest 进程；改成已退出的 owner，模拟原 CLI 终止后的恢复。
    execution["owner_pid"] = 2_147_483_647
    execution["owner_creation_token"] = None
    execution["lease_expires_at"] = "2000-01-01T00:00:00+00:00"
    execution["deadline"] = "2000-01-01T00:00:00+00:00"
    execution_path.write_text(
        json.dumps(execution, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(
        "vega.agent_change_driver.ensure_change_provider_ready",
        lambda *_args, **_kwargs: None,
    )
    reconciled = CliRunner().invoke(
        app,
        ["change", "--run", started.run_dir.name, "--timeout", "60"],
    )
    assert reconciled.exit_code == 2, reconciled.output
    current = json.loads(
        (started.run_dir / "agent-state.json").read_text(encoding="utf-8")
    )["data"]
    assert current["phase"] == "planning"
    assert current["active_planning_execution_id"] is None


def test_planning_runner_exception_keeps_live_execution_bound(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = SupervisorAgentRuntime(workspace).start_planning(
        repo,
        goal="调查一个异常退出的 Provider",
    )
    runner = _LeakingExceptionRunner()

    try:
        result = PlanningProposalRunner(
            workspace,
            runner=runner,
        ).run(started.run_dir.name, timeout_seconds=60)

        assert result.state.phase == "needs_human"
        assert result.state.active_planning_execution_id is not None
        assert not (result.run_dir / "planning-proposal.json").exists()
    finally:
        runner.close()


@pytest.mark.parametrize("changed_json", [False, True], ids=["intact", "mismatched-json"])
def test_planning_partial_publication_recovers_without_second_runner_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed_json: bool,
) -> None:
    import vega.agent_planning_publication as planning_publication_module

    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = SupervisorAgentRuntime(workspace).start_planning(
        repo,
        goal="修复示例函数",
    )
    proposal = _proposal_for_run(started.run_dir)
    runner = _CountingRunner(proposal.model_dump_json())
    original = planning_publication_module.write_redacted_text
    failed = False

    def fail_once(path: Path, text: str) -> None:
        nonlocal failed
        if path.name == "planning-proposal.md" and not failed:
            failed = True
            raise OSError("simulated report failure")
        original(path, text)

    monkeypatch.setattr(
        planning_publication_module,
        "write_redacted_text",
        fail_once,
    )
    runtime = PlanningProposalRunner(workspace, runner=runner)

    interrupted = runtime.run(started.run_dir.name, timeout_seconds=60)
    assert interrupted.state.phase == "planning"
    assert interrupted.state.active_planning_execution_id is None
    path = interrupted.run_dir / "planning-proposal.json"
    payload = json.loads(path.read_bytes())
    checkpoint = interrupted.run_dir / "checkpoints" / f"{interrupted.state.latest_checkpoint_id}.json"
    assert json.loads(checkpoint.read_bytes())["data"]["planning_proposal_digest"] == canonical_digest(payload)
    if changed_json:
        payload["contract_proposal"]["acceptance"][0] = "示例函数返回 3"
        path.write_text(json.dumps(payload), encoding="utf-8")
    recovered = runtime.run(started.run_dir.name, timeout_seconds=60)

    assert runner.calls == 1
    if changed_json:
        assert recovered.state.phase == "needs_human"
        assert "Planning Proposal 内容摘要不一致" in SupervisorAgentRuntime(workspace).status(started.run_dir.name)
        assert not (recovered.run_dir / "planning-proposal.md").exists()
    else:
        assert recovered.state.phase == "planning"
        assert (recovered.run_dir / "planning-proposal.md").is_file()


def test_planning_committed_publication_repairs_status_without_second_runner_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import vega.agent_planning_publication as planning_publication_module

    repo = _repo(tmp_path / "repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = SupervisorAgentRuntime(workspace).start_planning(
        repo,
        goal="修复示例函数",
    )
    proposal = _proposal_for_run(started.run_dir)
    runner = _CountingRunner(proposal.model_dump_json())
    original = planning_publication_module.write_status_card
    failed = False

    def fail_once(*args, **kwargs) -> None:
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("simulated status failure")
        original(*args, **kwargs)

    monkeypatch.setattr(
        planning_publication_module,
        "write_status_card",
        fail_once,
    )

    result = PlanningProposalRunner(workspace, runner=runner).run(
        started.run_dir.name,
        timeout_seconds=60,
    )

    assert result.state.phase == "planning"
    assert result.state.active_planning_execution_id is None
    assert runner.calls == 1
    assert "Planning Proposal 已生成" in (
        result.run_dir / "status-card.md"
    ).read_text(encoding="utf-8")


def test_planning_proposal_handoff_resumes_on_isolated_clone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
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
    stopped = SupervisorAgentRecovery(workspace).stop(
        published.run_dir.name,
        reason="已生成 Proposal，准备换机继续",
    )
    monkeypatch.chdir(workspace)
    watch = CliRunner().invoke(
        app,
        ["watch", "--run", stopped.run_dir.name, "--no-follow"],
    )
    assert watch.exit_code == 0, watch.output
    assert "agent / 开始只读调查" in watch.output
    assert "agent / Planning Proposal 已生成" in watch.output
    assert "agent / Planning 已停止" in watch.output
    handoff = runtime.handoff(
        stopped.run_dir.name,
        reason="换机继续编译 Planning Proposal",
    )
    card = load_task_card(handoff.task_card_path)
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

    restored = SupervisorAgentRuntime(next_workspace).resume_task_card(clone)
    no_call = _FailIfCalledRunner()
    resumed = PlanningProposalRunner(
        next_workspace,
        runner=no_call,
    ).run(restored.run_dir.name, timeout_seconds=60)

    assert restored.state.phase == "planning"
    assert restored.state.accepted_checkpoint_sha != proposal.source_revision
    assert (restored.run_dir / "planning-proposal.json").is_file()
    assert resumed.run_dir == restored.run_dir
    assert no_call.calls == 0


def test_blocked_planning_handoff_still_restores_for_human_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import vega.agent_handoff as handoff_module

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
    monkeypatch.setattr(
        handoff_module,
        "collect_handoff_issues",
        lambda *_: ["现场需要人工核对"],
    )
    handoff = runtime.handoff(published.run_dir.name, reason="换机人工核对")
    card = load_task_card(handoff.task_card_path)
    metadata = json.loads(
        (published.run_dir / "agent-run.json").read_text(encoding="utf-8")
    )
    managed_repo = Path(metadata["repo_path"])
    task_path = handoff.task_card_path.relative_to(managed_repo).as_posix()
    _git(managed_repo, "add", task_path)
    _git(managed_repo, "commit", "-m", "测试：提交 blocked Planning Handoff")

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

    assert card.status == "planning"
    assert restored.state.phase == "needs_human"
    assert restored.state.allowed_actions == ["human"]
    assert "Planning Handoff 仍需人工核对" in (
        restored.run_dir / "status-card.md"
    ).read_text(encoding="utf-8")


class _StaticRunner:
    def __init__(
        self,
        output: str,
        *,
        status: str = "success",
        error: str | None = None,
    ) -> None:
        self.output = output
        self.status = status
        self.error = error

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
        assert repo_path.is_dir()
        assert sandbox == "read-only"
        assert timeout_seconds == 60
        return RunnerResult(
            status=self.status,  # type: ignore[arg-type]
            output=self.output,
            error=self.error,
        )


class _WritingRunner(_StaticRunner):
    def run(self, prompt: str, repo_path: Path, **kwargs) -> RunnerResult:
        (repo_path / "src" / "example.py").write_text(
            "def value():\n    return 2\n",
            encoding="utf-8",
        )
        return super().run(prompt, repo_path, **kwargs)


class _CountingRunner(_StaticRunner):
    def __init__(self, output: str) -> None:
        super().__init__(output)
        self.calls = 0

    def run(self, prompt: str, repo_path: Path, **kwargs) -> RunnerResult:
        self.calls += 1
        return super().run(prompt, repo_path, **kwargs)


class _FailIfCalledRunner(_StaticRunner):
    def __init__(self) -> None:
        super().__init__("{}")
        self.calls = 0

    def run(self, prompt: str, repo_path: Path, **kwargs) -> RunnerResult:
        self.calls += 1
        raise AssertionError("已恢复的 Proposal 不应重新调用 Planner")


class _OwnedBlockingRunner:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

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
        assert sandbox == "read-only"
        assert execution_context is not None
        self.entered.set()
        assert self.release.wait(timeout=10)
        owned = run_owned_process(
            [
                sys.executable,
                "-c",
                "import time; time.sleep(30)",
            ],
            "",
            repo_path,
            timeout_seconds,
            execution_context,
        )
        return RunnerResult(
            status=owned.status,
            output=owned.output,
            error=owned.error,
            termination_unconfirmed=owned.termination_unconfirmed,
        )


class _BlockingSuccessRunner(_StaticRunner):
    def __init__(self, output: str) -> None:
        super().__init__(output)
        self.entered = threading.Event()
        self.release = threading.Event()

    def run(self, prompt: str, repo_path: Path, **kwargs) -> RunnerResult:
        self.entered.set()
        assert self.release.wait(timeout=10)
        return super().run(prompt, repo_path, **kwargs)


class _LeakingSuccessRunner(_StaticRunner):
    def __init__(self, output: str) -> None:
        super().__init__(output)
        self.process: subprocess.Popen[bytes] | None = None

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
        assert sandbox == "read-only"
        assert execution_context is not None
        controller = ExecutionController(execution_context)
        controller.prepare(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout_seconds,
        )
        self.process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=repo_path,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        controller.child_started(self.process.pid)
        return RunnerResult(status="success", output=self.output)

    def close(self) -> None:
        if self.process is None or self.process.poll() is not None:
            return
        self.process.terminate()
        self.process.wait(timeout=10)


class _LeakingExceptionRunner(_LeakingSuccessRunner):
    def __init__(self) -> None:
        super().__init__("{}")

    def run(self, prompt: str, repo_path: Path, **kwargs) -> RunnerResult:
        super().run(prompt, repo_path, **kwargs)
        raise RuntimeError("simulated provider crash")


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
                max_changed_files=2,
            ),
        ),
        execution_plan=PlanningExecutionPlan(
            work_items=[
                ExecutionWorkItem(
                    work_item_id="WI-01",
                    objective="修复示例函数并补回归测试",
                    likely_files=["src/example.py", "tests/test_example.py"],
                    verification=["python -m pytest -q"],
                )
            ],
            implementation_strategy=["先复现，再做最小修复"],
        ),
    )


def _repo(path: Path) -> Path:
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


@pytest.mark.parametrize(("source_path", "line_end", "blank", "error"), [
    pytest.param("src/missing.py", None, False, None, id="missing-hint"),
    pytest.param("src/example.py", None, False, None, id="existing-hint"),
    pytest.param(".env", None, False, "拒绝读取敏感路径", id="sensitive"),
    pytest.param("../outside.py", None, False, "observed_facts", id="outside"),
    pytest.param(None, None, True, "observed_facts", id="blank-command"),
    pytest.param("src/example.py", 2, False, None, id="valid-location"),
    pytest.param("src/missing.py", 2, False, "在 source revision 中不存在", id="missing-location"),
    pytest.param("src/example.py", 99, False, "所有事实均失去来源", id="line-outside-file"),
])
def test_planning_command_reference_preserves_verified_locations(
    tmp_path: Path, source_path: str | None, line_end: int | None,
    blank: bool, error: str | None,
) -> None:
    repo = _repo(tmp_path / "repo")
    runtime = SupervisorAgentRuntime(tmp_path)
    started = runtime.start_planning(repo, goal="修复示例函数")
    proposal = _proposal_for_run(started.run_dir)
    command = "git ls-tree --name-only HEAD -- src/missing.py"
    payload = proposal.model_dump(mode="json")
    payload["observed_facts"][0]["refs"] = [{
        "kind": "command", "command": " " if blank else command,
        "path": source_path, "line_start": 1 if line_end is not None else None,
        "line_end": line_end, "summary": "记录只读查询结果",
    }]

    result = PlanningProposalRunner(
        tmp_path, runner=_StaticRunner(json.dumps(payload)),
    ).run(started.run_dir.name, timeout_seconds=60)

    artifact = result.run_dir / "planning-proposal.json"
    if error:
        assert not artifact.exists()
        assert error in runtime.status(result.run_dir.name)
        return
    saved = PlanningProposal.model_validate_json(artifact.read_bytes())
    [fact] = saved.observed_facts
    [ref] = fact.refs
    assert fact.statement == proposal.observed_facts[0].statement
    assert ref.kind == "command" and ref.command == command
    assert ref.path == (source_path if line_end is not None else None)
    assert ref.line_end == line_end
    if line_end is None:
        report = (result.run_dir / "planning-proposal.md").read_text(encoding="utf-8")
        assert f"`{command}`" in report
    if source_path == "src/missing.py":
        # 已发布校验仍拒绝保留不存在的路径，清理只发生在首次解析。
        fact.refs = [ref.model_copy(update={"path": source_path})]
        with pytest.raises(ValueError, match="在 source revision 中不存在"):
            validate_planning_proposal(
                repo, saved, task_id=saved.task_id,
                user_goal=saved.user_goal, source_revision=saved.source_revision,
            )
