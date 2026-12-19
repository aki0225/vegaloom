from __future__ import annotations


import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import vega.agent_child_status as child_status_module
import vega.agent_cli_snapshot as cli_snapshot_module
import vega.agent_status_projection as status_projection_module
from vega.agent_change_presentation import ChangeDriverResult
from vega.agent_cli_snapshot import (
    AgentCliRun,
    AgentCliSnapshot,
    build_agent_cli_snapshot,
    resolve_agent_cli_run,
)
from vega.agent_cli_status import (
    explanation_json_payload,
    render_compact_agent_status,
    render_agent_explanation,
)
from vega.agent_explain import AgentExplanation
from vega.agent_child_status import AgentChildStatusSnapshot
from vega.agent_contract import AgentCheckpoint, canonical_digest
from vega.agent_persistence import load_agent_state, save_agent_checkpoint, save_agent_state
from vega.agent_runtime import SupervisorAgentRuntime
from vega.agent_runtime_logic import update_state
from vega.cli_entrypoint import app
from vega.provider_session import (
    ProviderSessionState,
    load_provider_sessions,
    save_provider_sessions,
)
from vega.run_status import run_status_payload


@pytest.mark.parametrize(
    ("reason_code", "explanation_run", "phase", "special"),
    [
        ("side_effects.unknown", "current", "needs_human", True),
        ("side_effects.unknown", "other", "needs_human", False),
        ("side_effects.declared", "current", "needs_human", False),
        ("budget.automatic_repair_exhausted", "current", "needs_human", False),
        ("side_effects.unknown", "current", "ready", False),
    ],
)
def test_change_and_next_steps_for_unknown_side_effects(
    tmp_path: Path, reason_code: str, explanation_run: str, phase: str, special: bool,
) -> None:
    target = AgentCliRun(tmp_path, tmp_path / "runs/current", "explicit")
    run = SimpleNamespace(
        run_dir=target.run_dir, plan=SimpleNamespace(unresolved_decisions=[]),
        state=SimpleNamespace(run_id="current", phase=phase, active_candidate_sha=None),
    )
    explanation = AgentExplanation(
        run_id=explanation_run, phase=phase, outcome="attention_required",
        source="decision", actor="runtime", reason_code=reason_code,
        reason="动态原因：立即重试", unknowns=["输入原文：重新授权"],
        safe_actions=["human.review", "evidence.inspect"],
    )
    snapshot = AgentCliSnapshot(target, {"run_id": "current", "agent_phase": phase}, explanation)
    result = ChangeDriverResult.attention(run, explanation, "workflow.needs_human", "人工边界", ())
    step = render_compact_agent_status(snapshot).split("- 下一步：", 1)[1].splitlines()[0]
    actions = render_agent_explanation(snapshot, full=False).split("## 下一步", 1)[1].split("## 证据引用")[0]

    assert result.reason_code == "workflow.needs_human" and result.exit_code == 2
    assert result.safe_actions == ("human.review", "evidence.inspect")
    assert actions.strip().splitlines() == [f"- {step}", "- 人工检查下方“证据引用”列出的 Artifact。"]
    if special:
        assert result.message == step
        assert "尚不清楚上次操作是否已对外生效" in step
        assert "先核对原执行记录和目标系统的实际结果，核实前不要重复操作" in step
        assert all(text not in step for text in ("授权", "动态原因", "输入原文", "立即重试"))
    else:
        assert result.message == result.as_payload()["message"] == "人工边界"
        assert "调整授权边界" in step


@pytest.mark.parametrize("phase", ["awaiting_approval", "completed", "needs_human"])
def test_compact_status_requires_authorization_review_and_locates_delivery(
    tmp_path: Path, phase: str,
) -> None:
    run_id = "example-agent"
    snapshot = AgentCliSnapshot(
        target=AgentCliRun(tmp_path, tmp_path / "runs" / run_id, "explicit"),
        status={
            "run_id": run_id, "agent_phase": phase,
            "accepted_checkpoint_sha": "b" * 40,
            "key_artifacts": [f"runs/{run_id}/agent-final-report.md"],
            "delivery": {"worktree_path": "worktree", "branch": "vega/task", "base_revision": "a" * 40},
        },
        explanation=AgentExplanation(
            run_id=run_id, phase=phase,
            outcome="completed" if phase == "completed" else "attention_required",
            source="phase", actor="runtime", reason_code="example", reason="测试状态",
            safe_actions=["plan.approve"] if phase == "awaiting_approval" else [],
        ),
    )

    status = render_compact_agent_status(snapshot)
    explanation = render_agent_explanation(snapshot, full=False)

    if phase == "awaiting_approval":
        for text in ("先核对", "change-contract.json", "execution-plan.json", "没有二次询问"):
            assert text in status and text in explanation
    if phase == "completed":
        for text in ("worktree", "vega/task", "a" * 40, "b" * 40, "agent-final-report.md"):
            assert text in status
    else:
        assert "累计 Diff 基线" not in status
        assert "- 报告：" not in status


@pytest.mark.parametrize(
    ("verification", "reason"),
    [
        ("passed", "高风险修改需要人工检查。"),
        ("failed", "高风险修改需要人工检查；同时验证未通过。"),
        ("not_run", "证据缺失，无法确认审查结果。"),
    ],
)
def test_status_review_gate_label_preserves_shared_reason_and_next_step(
    tmp_path: Path, verification: str, reason: str,
) -> None:
    snapshot = AgentCliSnapshot(
        target=AgentCliRun(tmp_path, tmp_path / "runs/example", "explicit"),
        status={
            "run_id": "example", "selected_run": {"run_id": "example"},
            "agent_phase": "needs_human", "review": "blocked", "risk": "blocked",
            "verification": verification, "allowed_actions": ["human"],
            "commit_recommended": False,
        },
        explanation=AgentExplanation(
            run_id="example", phase="needs_human", outcome="attention_required",
            source="evidence", actor="runtime", reason_code="example", reason=reason,
            safe_actions=["human.review"],
        ),
    )
    original = explanation_json_payload(snapshot, full=True)
    compact = render_compact_agent_status(snapshot)
    explained = render_agent_explanation(snapshot, full=False)

    assert "审查门禁（有效结论）：阻断" in compact
    assert "- Reviewer：" not in compact
    assert reason in compact and reason in explained
    next_step = compact.split("- 下一步：", 1)[1].splitlines()[0]
    assert next_step in explained
    assert "人工检查" in next_step
    assert explanation_json_payload(snapshot, full=True) == original
    assert snapshot.status["allowed_actions"] == ["human"]
    assert snapshot.status["commit_recommended"] is False


def test_status_selects_unique_change_run_from_repository_subdirectory(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    run = SupervisorAgentRuntime(repo).start_planning(
        repo,
        goal="修复设置页重复提交",
    )
    subdirectory = repo / "src" / "settings"
    subdirectory.mkdir(parents=True)
    monkeypatch.chdir(subdirectory)

    result = CliRunner().invoke(app, ["status", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["run_id"] == run.run_dir.name
    assert payload["selected_run"] == {
        "run_id": run.run_dir.name,
        "selection_source": "repository_active",
        "active": True,
    }
    assert payload["explanation"]["reason_code"] == "planning.required"
    assert payload["persisted_agent_state"]["run_id"] == run.run_dir.name
    assert "next_steps" not in payload
    assert {
        Path(item).name for item in payload["key_artifacts"]
    } >= {
        "status-card.md",
        "trace.jsonl",
        "planning-request.json",
        "project-context.md",
    }
    assert payload["review_queue_status"] == "not_used"
    assert "execution" in payload


def test_status_selects_explicit_change_run_from_repository_subdirectory(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    run = SupervisorAgentRuntime(repo).start_planning(
        repo,
        goal="显式查看指定任务",
    )
    subdirectory = repo / "src" / "settings"
    subdirectory.mkdir(parents=True)
    monkeypatch.chdir(subdirectory)

    result = CliRunner().invoke(
        app,
        ["status", "--run", run.run_dir.name, "--json"],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["run_id"] == run.run_dir.name
    assert payload["selected_run"]["selection_source"] == "explicit"


def test_status_rejects_multiple_active_change_runs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    runtime = SupervisorAgentRuntime(repo)
    first = runtime.start_planning(repo, goal="修复第一个问题")
    second = runtime.start_planning(repo, goal="修复第二个问题")
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(app, ["status"])

    assert result.exit_code != 0
    assert "多个未完成 ChangeRun" in result.output
    assert "拒绝自动选择" in result.output
    assert first.run_dir.name in result.output
    assert second.run_dir.name in result.output
    for command in ("status", "explain"):
        structured = CliRunner().invoke(app, [command, "--json"])
        assert structured.exit_code == 2
        payload = json.loads(structured.stdout)
        assert payload["run_id"] is None
        assert payload["reason_code"] == "run.multiple_active"
        assert all("--run" in action for action in payload["safe_actions"])


@pytest.mark.parametrize("command", ["status", "explain"])
def test_empty_repository_query_returns_json_and_next_step(tmp_path, monkeypatch, command) -> None:
    repo = _repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    result = CliRunner().invoke(app, [command, "--json"])
    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    assert payload["reason_code"] == "run.not_found"
    assert 'vega change "<需求>"' in payload["safe_actions"]
    text = CliRunner().invoke(app, [command])
    assert text.exit_code == 2
    assert "下一步" in text.output


@pytest.mark.parametrize("case", ["human", "active", "stale", "unconfirmed", "missing_report"])
def test_manual_inspection_locates_only_existing_bound_reports(tmp_path, case) -> None:
    child = tmp_path / "runs" / "child"
    review = child / "iterations/01/review-findings.md"
    review.parent.mkdir(parents=True)
    review.write_text("审查结论", encoding="utf-8")
    risk = review.with_name("risk-gate-report.md")
    risk.write_text("风险披露", encoding="utf-8")
    (child / "finish-summary.json").write_text(json.dumps({
        "run_id": "child", "key_artifacts": [str(review)],
    }), encoding="utf-8")
    if case == "missing_report":
        review.unlink()
    projection = SimpleNamespace(
        card=SimpleNamespace(phase="needs_human", evidence_health="stale" if case == "stale" else "passed",
                             workspace_current=True, integrity_warning=None),
        state=SimpleNamespace(active_child_run="child" if case == "active" else None,
                              active_operation_id=None, active_planning_execution_id=None),
        execution={"status": "completed", "termination_unconfirmed": True} if case == "unconfirmed" else None,
        provider_warnings=(), last_child_run="child",
        observation=SimpleNamespace(external_side_effects="none"),
    )
    target = AgentCliRun(tmp_path, tmp_path / "runs/parent", "explicit")
    delivery = cli_snapshot_module._manual_inspection(projection, target, {"worktree_path": "code", "base_revision": "a" * 40})
    if case in {"active", "stale", "unconfirmed"}:
        assert delivery == {}
        return
    assert delivery["reports"] == ([] if case == "missing_report" else [str(review.resolve()), str(risk.resolve())])
    snapshot = AgentCliSnapshot(target, {"agent_phase": "needs_human", "delivery": delivery,
        "active_candidate_sha": "b" * 40}, AgentExplanation(run_id="parent", phase="needs_human",
        outcome="attention_required", source="phase", actor="runtime", reason_code="example", reason="需人工"))
    rendered = render_compact_agent_status(snapshot)
    assert "人工检查入口（非交付成功）" in rendered
    assert "git diff" in rendered and "b" * 40 in rendered


def test_status_default_full_and_explain_share_read_only_snapshot(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    run = SupervisorAgentRuntime(repo).start_planning(
        repo,
        goal="修复导出按钮无响应",
    )
    monkeypatch.chdir(repo)
    before = _artifact_snapshot(run.run_dir)

    compact = CliRunner().invoke(app, ["status"])
    full = CliRunner().invoke(app, ["status", "--full"])
    explanation = CliRunner().invoke(app, ["explain"])
    explanation_json = CliRunner().invoke(app, ["explain", "--json"])

    assert compact.exit_code == 0, compact.output
    assert full.exit_code == 0, full.output
    assert explanation.exit_code == 0, explanation.output
    assert explanation_json.exit_code == 0, explanation_json.output
    assert "# Vega Status" in compact.output
    assert "执行会话" in compact.output
    assert "Verification：尚未运行" in compact.output
    assert "原因：当前任务仍需完成只读调查和合同编译。" in compact.output
    assert (
        f"下一步：在 Run Workspace `{repo}` 目录执行 "
        f"`vega change --run {run.run_dir.name}`"
    ) in compact.output
    assert "下一步：读取" not in compact.output
    assert "# Vega Agent" in full.output
    assert "## 为什么停在这里" in explanation.output
    assert "## 下一步" in explanation.output
    assert "## 安全动作" not in explanation.output
    assert f"vega change --run {run.run_dir.name}" in explanation.output
    assert f"Run Workspace `{repo}`" in explanation.output
    assert "原因代码：`planning.required`" in explanation.output
    json_payload = json.loads(explanation_json.output)
    assert json_payload["selected_run"]["run_id"] == run.run_dir.name
    assert json_payload["explanation"]["reason_code"] == "planning.required"
    assert json_payload["explanation"]["safe_actions"] == [
        "run.continue",
        "run.stop",
    ]
    assert "status" not in json_payload
    assert _artifact_snapshot(run.run_dir) == before


def test_explain_uses_change_command_for_separate_workspace(
    tmp_path: Path,
    monkeypatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    repo = _repo(tmp_path / "repo")
    run = SupervisorAgentRuntime(workspace).start_planning(
        repo,
        goal="验证独立 Workspace 的继续命令",
    )
    monkeypatch.chdir(workspace)

    result = CliRunner().invoke(
        app,
        ["explain", "--run", run.run_dir.name],
    )

    assert result.exit_code == 0, result.output
    assert f"Run Workspace `{workspace}`" in result.output
    assert f"vega run --run {run.run_dir.name}" not in result.output
    assert f"vega change --run {run.run_dir.name}" in result.output


@pytest.mark.parametrize(
    ("mutations", "expected_exit"),
    [(1, 0), (2, 2)],
)
def test_status_snapshot_retries_once_then_fails_closed_on_continuous_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutations: int,
    expected_exit: int,
) -> None:
    repo = _repo(tmp_path / "repo")
    run = SupervisorAgentRuntime(repo).start_planning(
        repo,
        goal="修复状态竞态",
    )
    monkeypatch.chdir(repo)
    original = cli_snapshot_module.build_agent_explanation
    calls = 0

    def mutate_after_explanation(*args, **kwargs):
        nonlocal calls
        result = original(*args, **kwargs)
        calls += 1
        if calls <= mutations:
            path = run.run_dir / "agent-state.json"
            state = load_agent_state(path)
            save_agent_state(
                path,
                update_state(
                    state,
                    state_version=state.state_version + 1,
                ),
            )
        return result

    monkeypatch.setattr(
        cli_snapshot_module,
        "build_agent_explanation",
        mutate_after_explanation,
    )

    result = CliRunner().invoke(app, ["status"])

    assert result.exit_code == expected_exit, result.output
    assert calls == (2 if mutations else 1)
    if expected_exit == 0:
        assert "# Vega Status" in result.output
    else:
        assert "状态快照构建期间持续变化" in result.output


@pytest.mark.parametrize(
    ("mutations", "expected_exit"),
    [(1, 0), (2, 2)],
)
def test_status_snapshot_binds_provider_session_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutations: int,
    expected_exit: int,
) -> None:
    repo = _repo(tmp_path / "repo")
    run = SupervisorAgentRuntime(repo).start_planning(
        repo,
        goal="绑定 Provider Session 快照",
    )
    save_provider_sessions(
        run.run_dir,
        ProviderSessionState(run_id=run.run_dir.name),
    )
    monkeypatch.chdir(repo)
    original = cli_snapshot_module.build_agent_explanation
    calls = 0

    def mutate_after_explanation(*args, **kwargs):
        nonlocal calls
        result = original(*args, **kwargs)
        calls += 1
        if calls <= mutations:
            path = run.run_dir / "provider-sessions.json"
            provider_state = load_provider_sessions(run.run_dir)
            provider_state.revision += 1
            save_provider_sessions(path.parent, provider_state)
        return result

    monkeypatch.setattr(
        cli_snapshot_module,
        "build_agent_explanation",
        mutate_after_explanation,
    )

    result = CliRunner().invoke(app, ["status"])

    assert result.exit_code == expected_exit, result.output
    assert calls == (2 if mutations else 1)
    if expected_exit == 0:
        assert "# Vega Status" in result.output
    else:
        assert "状态快照构建期间持续变化" in result.output


@pytest.mark.parametrize("entrypoint", ["snapshot", "generic"])
def test_status_snapshot_reuses_one_live_child_stage_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entrypoint: str,
) -> None:
    repo = _repo(tmp_path / "repo")
    run = SupervisorAgentRuntime(repo).start_planning(
        repo,
        goal="验证同一状态快照",
    )
    stages = iter(["verify", "review"])
    calls = 0

    def next_stage(*_args, **_kwargs) -> AgentChildStatusSnapshot:
        nonlocal calls
        calls += 1
        return AgentChildStatusSnapshot(
            child_run=None,
            child_dir=None,
            child_state=None,
            live_stage=next(stages),
        )

    monkeypatch.setattr(
        status_projection_module,
        "capture_trusted_child_status",
        next_stage,
    )
    monkeypatch.setattr(
        child_status_module,
        "capture_trusted_child_status",
        next_stage,
    )

    if entrypoint == "generic":
        payload = run_status_payload(repo, run.run_dir.name)
        snapshot = None
    else:
        snapshot = build_agent_cli_snapshot(
            resolve_agent_cli_run(repo, run.run_dir.name),
            include_full=True,
        )
        payload = snapshot.status

    assert calls == 1
    assert payload["live_child_stage"] == "verify"
    if snapshot is not None:
        assert snapshot.full_status is not None
        assert "Core 子流程：`verify`" in snapshot.full_status
        assert "Core 子流程：`review`" not in snapshot.full_status


def test_status_snapshot_does_not_follow_unverified_decision_traversal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    run = SupervisorAgentRuntime(repo).start_planning(
        repo,
        goal="验证 Decision 引用边界",
    )
    state_path = run.run_dir / "agent-state.json"
    state = load_agent_state(state_path)
    checkpoint = AgentCheckpoint(
        checkpoint_id="checkpoint-escape",
        run_id=state.run_id,
        state_version=state.state_version + 1,
        reason="检查损坏引用",
        status="uncertain",
        phase="planning",
        workspace_fingerprint=state.workspace_fingerprint,
    )
    data = checkpoint.model_dump(mode="json")
    data["evidence_refs"] = ["decisions/../../outside.json"]
    checkpoint_path = run.run_dir / "checkpoints" / "checkpoint-escape.json"
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    checkpoint_path.write_text(
        json.dumps(
            {
                "kind": "agent_checkpoint",
                "data": data,
                "digest": canonical_digest(data),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    save_agent_state(
        state_path,
        update_state(
            state,
            state_version=state.state_version + 1,
            latest_checkpoint_id=checkpoint.checkpoint_id,
        ),
    )
    outside = run.run_dir.parent / "outside.json"
    outside.write_text('{"secret":"do-not-read"}\n', encoding="utf-8")
    original_open = Path.open

    def guarded_open(path: Path, *args, **kwargs):
        if path.resolve(strict=False) == outside.resolve(strict=True):
            pytest.fail("状态快照读取了越界 Decision")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)

    snapshot = build_agent_cli_snapshot(
        resolve_agent_cli_run(repo, run.run_dir.name),
    )

    assert snapshot.status["agent_phase"] == "needs_human"
    assert snapshot.explanation is not None
    assert snapshot.explanation.block_category == "evidence"


def test_generic_status_rejects_corrupt_trace_with_blocked_checkpoint(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    run = SupervisorAgentRuntime(repo).start_planning(repo, goal="保留 Trace 读取边界")
    state = update_state(
        run.state,
        state_version=run.state.state_version + 1,
        latest_checkpoint_id="checkpoint-blocked",
    )
    checkpoint = AgentCheckpoint(
        checkpoint_id=state.latest_checkpoint_id,
        run_id=state.run_id,
        state_version=state.state_version,
        reason="Trace 已损坏，等待人工检查",
        status="blocked",
        phase=state.phase,
        current_work_item=state.current_work_item,
        workspace_fingerprint=state.workspace_fingerprint,
        pending_actions=["human"],
    )
    save_agent_checkpoint(
        run.run_dir / "checkpoints" / f"{checkpoint.checkpoint_id}.json",
        checkpoint,
    )
    save_agent_state(run.run_dir / "agent-state.json", state)
    (run.run_dir / "trace.jsonl").write_text('{"event":\n', encoding="utf-8", newline="\n")

    with pytest.raises(ValueError, match="trace.jsonl"):
        run_status_payload(repo, run.run_dir.name)


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "main"],
        cwd=path,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Vega Test"],
        cwd=path,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "vega@example.invalid"],
        cwd=path,
        check=True,
    )
    (path / ".gitignore").write_text(
        "runs/\n.vega-worktrees/\n",
        encoding="utf-8",
        newline="\n",
    )
    (path / "README.md").write_text("fixture\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return path.resolve()


def _artifact_snapshot(run_dir: Path) -> dict[str, tuple[int, bytes]]:
    return {
        path.relative_to(run_dir).as_posix(): (path.stat().st_mtime_ns, path.read_bytes())
        for path in sorted(run_dir.rglob("*"))
        if path.is_file()
    }


def test_latest_empty_json_keeps_exit_one(tmp_path, monkeypatch):
    import json
    from typer.testing import CliRunner
    from vega.cli_entrypoint import app

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["latest", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["reason_code"] == "run.not_found"
    assert payload["run_id"] is None and payload["outcome"] == "error"
    assert CliRunner().invoke(app, ["latest"]).stdout.strip() == "未找到 Agent run。"
