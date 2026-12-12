from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

import vega.agent_change_cli as change_cli_module
import vega.agent_change_driver as driver_module
import vega.agent_change_execution as execution_module
import vega.agent_change_task_card as task_card_module
from vega.agent_change_contract import (
    ChangeAuthorityEnvelope,
    ChangeContract,
    ChangeSideEffectPolicy,
    ExecutionPlan,
    ExecutionWorkItem,
)
from vega.agent_change_driver import AgentChangeDriver, ChangeDriverResult
from vega.agent_change_presentation import build_change_approval_snapshot
from vega.agent_cli_interaction import InteractionPumpUpdate
from vega.agent_contract import AgentState
from vega.agent_persistence import save_agent_state
from vega.agent_planning import (
    PlanningContractProposal,
    PlanningExecutionPlan,
    PlanningObservedFact,
    PlanningProposal,
    PlanningSourceRef,
)
from vega.agent_planning_runtime import PlanningProposalRunner
from vega.agent_run import AgentRun
from vega.agent_runtime import SupervisorAgentRuntime
from vega.agent_runtime_support import bound_repo, load_agent_bundle
from vega.cli_entrypoint import app
from vega.provider_session import (
    PendingInteraction,
    ProviderSessionHandle,
    ProviderSessionState,
    load_provider_sessions,
    save_provider_sessions,
)
from vega.runner import RunnerResult


@pytest.mark.parametrize("candidate_bound", [False, True])
def test_change_replan_with_existing_contract_preserves_evidence_without_planner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    candidate_bound: bool,
) -> None:
    repo = _repo(tmp_path / "repo")
    runtime = SupervisorAgentRuntime(repo)
    started = runtime.start_change(
        repo, contract=_contract(), execution_plan=_execution_plan(),
    )
    approved = runtime.approve(started.run_dir.name, actor="user")
    state = AgentState.model_validate({
        **approved.state.model_dump(mode="json"),
        "phase": "planning",
        "approved_plan_digest": None,
        "active_candidate_sha": "a" * 40 if candidate_bound else None,
        "allowed_actions": ["replan", "human"],
    })
    save_agent_state(approved.run_dir / "agent-state.json", state)
    evidence_names = ("agent-state.json", "agent-plan.json", "change-contract.json")
    before = {name: (approved.run_dir / name).read_bytes() for name in evidence_names}
    monkeypatch.setattr(
        driver_module, "ensure_change_provider_ready",
        lambda _: pytest.fail("已有合同的 replan 不得准备 Provider"),
    )
    monkeypatch.setattr(
        PlanningProposalRunner, "run",
        lambda *args, **kwargs: pytest.fail("已有合同的 replan 不得调用初始 Planner"),
    )

    result = AgentChangeDriver(repo, repo, provider="claude").change(
        run=approved.run_dir.name,
    )

    assert result.outcome == "attention_required"
    assert result.reason_code == "workflow.replan_required"
    assert result.safe_actions == ("plan.revise", "status.view_full", "run.stop")
    assert result.run is not None
    assert result.run.state == state
    assert _contract().authority_envelope.max_auto_replans == 0
    assert {name: (approved.run_dir / name).read_bytes() for name in evidence_names} == before


@pytest.mark.parametrize("retry_fails", [False, True])
def test_change_routes_existing_verification_retry_without_worker_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retry_fails: bool,
) -> None:
    repo = _repo(tmp_path / "repo")
    runtime = SupervisorAgentRuntime(repo)
    started = runtime.start_change(repo, contract=_contract(), execution_plan=_execution_plan())
    ready = runtime.approve(started.run_dir.name)
    calls: list[str] = []

    class StaticRetry:
        def __init__(self, *args, **kwargs):
            pass

        def run(self, run):
            calls.append(run)
            if retry_fails:
                raise ValueError("验证恢复证据损坏")
            from vega.agent_recovery import SupervisorAgentRecovery
            return SupervisorAgentRecovery(repo).stop(run, reason="测试恢复结束")

    monkeypatch.setattr(driver_module, "verification_retry_requested", lambda *args: True)
    monkeypatch.setattr(driver_module, "SupervisorAgentVerificationRetry", StaticRetry)
    monkeypatch.setattr(
        driver_module, "ensure_change_provider_ready",
        lambda *args: pytest.fail("验证恢复不得改派 Coding Worker"),
    )
    driver = AgentChangeDriver(repo, repo)
    if retry_fails:
        with pytest.raises(ValueError, match="验证恢复证据损坏"):
            driver.change(run=ready.run_dir.name)
    else:
        result = driver.change(run=ready.run_dir.name)
        assert result.run is not None and result.run.state.phase == "stopped"
    assert calls == [ready.run_dir.name]


@pytest.mark.parametrize(
    ("provider", "permissions", "fresh"),
    [("claude", None, False), ("codex", "auto-review", False), ("codex", None, True)],
)
def test_change_creates_planning_run_and_stops_at_non_tty_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str, permissions: str | None, fresh: bool,
) -> None:
    repo = _repo(tmp_path / "repo")
    original_planning_runner = PlanningProposalRunner

    class StaticPlanningRunner:
        def __init__(self, workspace: Path, **_: object) -> None:
            self.workspace = workspace

        def run(self, run: str, *, timeout_seconds: int) -> AgentRun:
            run_dir, _, _, _ = load_agent_bundle(self.workspace, run)
            return original_planning_runner(
                self.workspace,
                runner=_StaticRunner(_proposal_for_run(run_dir).model_dump_json()),
            ).run(run, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(driver_module, "PlanningProposalRunner", StaticPlanningRunner)
    monkeypatch.setattr(
        driver_module,
        "ensure_change_provider_ready",
        lambda _: None,
    )

    result = AgentChangeDriver(
        repo,
        repo,
        provider=provider,
        worker_permissions=permissions,
        fresh_session=fresh,
        interactive=False,
        json_output=True,
        timeout_seconds=60,
    ).change(text="修复示例函数")

    assert result.exit_code == 2
    assert result.reason_code == "approval.contract_required"
    assert result.run is not None
    assert result.run.state.phase == "awaiting_approval"
    assert not result.run.state.active_child_run
    assert (result.run.run_dir / "plan-card.md").is_file()
    assert load_provider_sessions(result.run.run_dir).worker_permission_mode == permissions
    continued = AgentChangeDriver(
        repo, repo, provider=provider, fresh_session=fresh,
    ).change(run=result.run.run_dir.name)
    assert continued.reason_code == "approval.contract_required"


def test_change_requires_explicit_permissions_before_first_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        PlanningProposalRunner, "run",
        lambda *a, **kw: pytest.fail("缺少权限时不得调用首次模型"),
    )
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("非交互不得读取 stdin"))
    response = CliRunner().invoke(app, ["change", "修复示例函数", "--json"])
    assert response.exit_code == 1
    payload = json.loads(response.output)
    assert "vega change --run " in payload["message"]
    assert "--worker-permissions ask" in payload["message"]
    assert "auto-review" in payload["message"] and "full-access" in payload["message"]
    runs = list((repo / "runs").glob("*-agent"))
    assert len(runs) == 1
    assert runs[0].name in payload["message"]
    assert load_provider_sessions(runs[0]).worker_permission_source is None


@pytest.mark.parametrize("case", ["changed", "human", "active", "retired", "fresh", "claude", "unsupported"])
def test_change_rejects_unsafe_permission_rebinding(tmp_path: Path, case: str) -> None:
    repo = _repo(tmp_path / "repo")
    runtime = SupervisorAgentRuntime(repo)
    current = runtime.start_change(repo, contract=_contract(), execution_plan=_execution_plan())
    AgentChangeDriver(repo, repo, worker_permissions="ask").change(run=current.run_dir.name)
    sessions = load_provider_sessions(current.run_dir)
    if case in {"human", "active"}:
        sessions.handles["worker"] = ProviderSessionHandle(
            role="worker", owner="human" if case == "human" else "vega",
            lifecycle="active" if case == "active" else "idle", thread_id="thread-1",
        )
        save_provider_sessions(current.run_dir, sessions)
    if case == "retired":
        current.state.execution_protocol = 1
        save_agent_state(current.run_dir / "agent-state.json", current.state)
    before = (current.run_dir / "provider-sessions.json").read_bytes()
    mode = {"changed": "full-access", "unsupported": "unknown"}.get(case, "ask")
    with pytest.raises(ValueError):
        AgentChangeDriver(
            repo, repo, worker_permissions=mode,
            fresh_session=case == "fresh", provider="claude" if case == "claude" else "codex",
        ).change(run=current.run_dir.name)
    assert (current.run_dir / "provider-sessions.json").read_bytes() == before


@pytest.mark.parametrize("config_text", [None, "verification: {commands: []}\n"])
def test_change_rejects_missing_fixed_config_before_creating_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config_text: str | None,
) -> None:
    repo = _repo(tmp_path / "repo")
    config = repo / ".vega.yaml"
    if config_text is None:
        config.unlink()
    else:
        config.write_text(config_text, encoding="utf-8")
    _git(repo, "add", ".vega.yaml")
    _git(repo, "commit", "-m", "移除必需验证配置")
    driver = AgentChangeDriver(repo, repo)
    monkeypatch.setattr(
        driver.runtime, "start_planning",
        lambda *a, **kw: pytest.fail("配置缺失时不应创建调查或调用模型"),
    )

    with pytest.raises(ValueError, match="自然语言 Change 需要") as error:
        driver.change(text="修复示例函数")
    if config_text is None:
        assert "HEAD 中缺少已提交配置" in str(error.value)
        assert "vega config check --repo . --change" in str(error.value)


@pytest.mark.parametrize(
    ("approval", "policy_enabled"),
    [("human", False), ("bounded", True)],
)
def test_change_continues_unique_run_through_existing_approval_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    approval: str,
    policy_enabled: bool,
) -> None:
    repo = _repo(tmp_path / "repo", policy_enabled=policy_enabled)
    runtime = SupervisorAgentRuntime(repo)
    started = runtime.start_change(
        repo,
        contract=_contract(),
        execution_plan=_execution_plan(),
    )
    adapter_calls: list[str] = []
    prompts: list[str] = []

    class StaticAdapter:
        def __init__(self, workspace: Path, **_: object) -> None:
            self.workspace = workspace

        def run_attempt(self, run: str, *, timeout_seconds: int) -> AgentRun:
            assert timeout_seconds == 60
            run_dir, state, plan, _ = load_agent_bundle(self.workspace, run)
            adapter_calls.append(run)
            state = AgentState.model_validate({
                **state.model_dump(mode="json"),
                "state_version": state.state_version + 1,
                "phase": "needs_human", "allowed_actions": ["human"],
            })
            save_agent_state(run_dir / "agent-state.json", state)
            return AgentRun(run_dir=run_dir, state=state, plan=plan)

    monkeypatch.setattr(
        execution_module,
        "SupervisorAgentProviderAdapter",
        StaticAdapter,
    )
    monkeypatch.setattr(
        driver_module,
        "ensure_change_provider_ready",
        lambda _: None,
    )
    driver = AgentChangeDriver(
        repo,
        repo,
        provider="claude",
        approval=approval,  # type: ignore[arg-type]
        interactive=approval == "human",
        confirm=lambda prompt: prompts.append(prompt) is None,
        timeout_seconds=60,
    )

    result = driver.change()

    assert result.reason_code == "workflow.needs_human"
    assert adapter_calls == [started.run_dir.name]
    _, state, _, _ = load_agent_bundle(repo, started.run_dir.name)
    assert state.phase == "needs_human"
    if approval == "human":
        assert len(prompts) == 1
        assert "目标：修复示例函数" in prompts[0]
        assert "Contract digest：" in prompts[0]
    else:
        assert prompts == []
        contract = json.loads(
            (started.run_dir / "change-contract.json").read_text(encoding="utf-8")
        )
        assert contract["approval_source"] == "bounded"


@pytest.mark.parametrize("work_item_count,repair_rounds", [(7, 1), (1, 12)])
def test_driver_advances_more_than_twelve_contract_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, work_item_count: int, repair_rounds: int,
) -> None:
    """调度夹具只验证阶段循环容量，不把模拟阶段结果作为 Core 成功证据。"""
    repo = _repo(tmp_path / "repo")
    contract = _contract()
    contract.authority_envelope.max_repair_rounds = repair_rounds
    contract.authority_envelope.max_auto_replans = 0
    contract.authority_envelope.max_review_rounds = repair_rounds + 2
    plan = _execution_plan()
    template = plan.work_items[0]
    plan = plan.model_validate({
        **plan.model_dump(),
        "work_items": [template.model_copy(update={"work_item_id": f"WI-{index + 1:02d}"})
                       for index in range(work_item_count)],
    })
    runtime = SupervisorAgentRuntime(repo)
    started = runtime.start_change(repo, contract=contract, execution_plan=plan)
    approved = runtime.approve(started.run_dir.name, actor="user")
    driver = AgentChangeDriver(repo, repo, provider="claude", timeout_seconds=60)
    calls = 0
    attempts = work_item_count * (1 + repair_rounds)

    def advance(current, provider):
        nonlocal calls
        assert provider == "claude"
        if calls == attempts:
            return ChangeDriverResult(run=current, outcome="completed", reason_code="workflow.completed",
                                      message="模拟阶段序列结束", safe_actions=())
        calls += 1
        return AgentRun(run_dir=current.run_dir, plan=current.plan, state=current.state.model_copy(update={
            "state_version": current.state.state_version + 1,
            "current_work_item": plan.work_items[(calls - 1) // (1 + repair_rounds)].work_item_id,
        }))

    monkeypatch.setattr(driver, "_advance_phase", advance)
    result = driver._drive(approved)
    assert result.outcome == "completed" and calls == attempts > 12


@pytest.mark.parametrize("damage", [None, "drift", "unknown", "source", "active", "handoff"])
def test_paused_change_guidance(tmp_path, monkeypatch, damage):
    from vega.agent_recovery import SupervisorAgentRecovery

    repo = _repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    runtime = SupervisorAgentRuntime(repo)
    started = runtime.start_change(repo, contract=_contract(), execution_plan=_execution_plan())
    run = started.run_dir.name
    runtime.approve(run, actor="user")
    recovery = SupervisorAgentRecovery(repo)
    paused = recovery.pause(run, reason="切换会话")
    checkpoint = paused.run_dir / "checkpoints" / f"{paused.state.latest_checkpoint_id}.json"
    if damage == "drift":
        (bound_repo(paused.run_dir) / "src" / "example.py").write_text("drift", encoding="utf-8")
    elif damage == "active":
        monkeypatch.setattr("vega.agent_status_sources.latest_execution_payload",
                            lambda *args: {"status": "running"})
    elif damage == "handoff":
        state = paused.state.model_copy(update={"handoff_status": "handoff_ready"})
        save_agent_state(paused.run_dir / "agent-state.json", state)
    elif damage:
        data = json.loads(checkpoint.read_bytes())
        if damage == "unknown":
            data["external_side_effects"] = "unknown"
        else:
            data["resume_source_checkpoint"] = None
        checkpoint.write_text(json.dumps(data), encoding="utf-8")

    runner = CliRunner()
    before = {p: p.read_bytes() for p in [paused.run_dir / "agent-state.json", checkpoint,
                                        paused.run_dir / "trace.jsonl"]}
    command = f"vega resume --run {run}"
    for name in (("status",) if damage else ("status", "explain", "change")):
        result = runner.invoke(app, [name, "--run", run, "--json"])
        assert result.exit_code == (2 if name == "change" else 0), result.output
        payload = json.loads(result.stdout)
        actions = payload.get("explanation", payload)["safe_actions"]
        if damage:
            assert "run.resume" not in actions
        else:
            assert actions[0] == "run.resume"
    for args in ([["status", "--full"]] if damage else [["status"], ["status", "--full"], ["explain"]]):
        result = runner.invoke(app, [*args, "--run", run])
        assert result.exit_code == 0, result.output
        assert (command in result.stdout) == (damage is None)
    assert {p: p.read_bytes() for p in before} == before
    if damage is None:
        assert recovery.resume_local(run).state.phase == "ready"
    elif damage != "active":
        with pytest.raises(ValueError):
            recovery.resume_local(run)


def test_driver_keeps_total_step_allowance_when_external_revision_shortens_plan(tmp_path, monkeypatch):
    from vega.agent_change_control import change_budget_snapshot
    from vega.agent_recovery import SupervisorAgentRecovery

    repo = _repo(tmp_path / "repo")
    runtime = SupervisorAgentRuntime(repo)
    contract = _contract()
    contract.authority_envelope.max_auto_replans = 1
    contract.authority_envelope.max_repair_rounds = 0
    contract.authority_envelope.max_verification_retries = 0
    plan = _execution_plan()
    plan = ExecutionPlan.model_validate({
        **plan.model_dump(),
        "work_items": [plan.work_items[0].model_copy(update={"work_item_id": f"WI-{i:02d}"})
                       for i in range(1, 9)],
    })
    started = runtime.start_change(repo, contract=contract, execution_plan=plan)
    approved = runtime.approve(started.run_dir.name, actor="user")
    contract_bytes = (approved.run_dir / "change-contract.json").read_bytes()
    approved_contract = ChangeContract.model_validate_json(contract_bytes)
    recovery = SupervisorAgentRecovery(repo)
    calls = 0
    budgets = []

    def ready_boundary(current, provider):
        # 确定性调度接缝：真实暂停/恢复形成阶段推进，不声称运行过 Worker 或模型。
        nonlocal calls
        calls += 1
        if calls == 17:
            # 模拟另一个 CLI 在无活动 Writer 的明确同步点，使用公开修订 API。
            revised = runtime.revise_change(current.run_dir.name,
                proposed_contract=approved_contract,
                proposed_execution_plan=ExecutionPlan.model_validate({
                    **plan.model_dump(), "plan_revision": 2, "work_items": [plan.work_items[0]],
                }))
            budgets.append(change_budget_snapshot(revised.run_dir, revised.state, approved_contract))
            return revised
        if calls > 17:
            return recovery.stop(current.run_dir.name, reason="调度夹具到达预定终点")
        recovery.pause(current.run_dir.name, reason="调度同步点")
        return recovery.resume_local(current.run_dir.name)

    driver = AgentChangeDriver(repo, repo, provider="claude", timeout_seconds=60)
    monkeypatch.setattr(driver, "_run_ready", ready_boundary)
    result = driver.change(run=approved.run_dir.name)
    assert result.reason_code == "workflow.stopped" and calls == 18
    assert (approved.run_dir / "change-contract.json").read_bytes() == contract_bytes
    after = change_budget_snapshot(result.run.run_dir, result.run.state, approved_contract)
    assert after == budgets[0]
    assert after.auto_replans_used == 1
    assert after.worker_attempts_used == after.repair_rounds_used == after.verification_retries_used == 0


@pytest.mark.parametrize("limit_change", ["stable", "shrinks", "grows"])
def test_driver_stops_at_total_step_limit(tmp_path, monkeypatch, limit_change):
    repo = _repo(tmp_path / "repo")
    runtime = SupervisorAgentRuntime(repo)
    started = runtime.start_change(repo, contract=_contract(), execution_plan=_execution_plan())
    approved = runtime.approve(started.run_dir.name, actor="user")
    driver = AgentChangeDriver(repo, repo, provider="claude", timeout_seconds=60)
    calls = 0

    def advance(current, provider):
        nonlocal calls
        calls += 1
        return AgentRun(run_dir=current.run_dir, plan=current.plan, state=current.state.model_copy(update={
            "state_version": current.state.state_version + 1,
        }))

    monkeypatch.setattr(driver, "_advance_phase", advance)
    def limit(*_):
        if limit_change == "shrinks" and calls >= 1:
            return 1
        if limit_change == "grows" and calls >= 3:
            return 5
        return 3

    monkeypatch.setattr(driver_module, "change_phase_step_limit", limit)
    with pytest.raises(ValueError, match="超过允许的阶段推进次数"):
        driver._drive(approved)
    assert calls == (5 if limit_change == "grows" else 3)


@pytest.mark.parametrize("consumer", ["budget", "approval"])
def test_change_revalidates_context_once_per_call(tmp_path, monkeypatch, consumer):
    repo = _repo(tmp_path / "repo")
    started = SupervisorAgentRuntime(repo).start_change(
        repo, contract=_contract(), execution_plan=_execution_plan(),
    )
    contract = started.run_dir / "change-contract.json"
    plan = started.run_dir / "execution-plan.json"
    reads = []
    read_text = Path.read_text

    def track_read(path, *args, **kwargs):
        if path in (contract, plan):
            reads.append(path)
        return read_text(path, *args, **kwargs)

    def consume():
        if consumer == "budget":
            return execution_module.change_phase_step_limit(repo, started)
        return build_change_approval_snapshot(started)

    monkeypatch.setattr(Path, "read_text", track_read)
    consume()
    assert reads.count(contract) == reads.count(plan) == 1
    changed = _execution_plan()
    changed.work_items[0].objective = "未批准的目标"
    plan.write_text(changed.model_dump_json(), encoding="utf-8")
    with pytest.raises(ValueError, match="不再是当前 ChangeRun 合同的有效投影"):
        consume()


def test_change_rejects_approval_when_prompted_revision_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    runtime = SupervisorAgentRuntime(repo)
    started = runtime.start_change(
        repo,
        contract=_contract(),
        execution_plan=_execution_plan(),
    )

    def revise_after_prompt(prompt: str) -> bool:
        assert "Contract revision：1" in prompt
        revised_contract = ChangeContract.model_validate(
            {
                **_contract().model_dump(mode="json"),
                "contract_revision": 2,
                "acceptance": ["示例函数返回 3"],
            }
        )
        revised_plan = ExecutionPlan.model_validate(
            {
                **_execution_plan().model_dump(mode="json"),
                "contract_revision": 2,
                "plan_revision": 2,
                "unresolved_decisions": ["第三版是否保留旧行为？"],
                "work_items": [
                    {
                        **_execution_plan().work_items[0].model_dump(mode="json"),
                        "objective": "修改实现使示例函数返回 3",
                    }
                ],
            }
        )
        runtime.revise_change(
            started.run_dir.name,
            proposed_contract=revised_contract,
            proposed_execution_plan=revised_plan,
        )
        return True

    monkeypatch.setattr(
        driver_module,
        "ensure_change_provider_ready",
        lambda _: pytest.fail("版本变化后不得启动 Worker"),
    )
    result = AgentChangeDriver(
        repo,
        repo,
        provider="claude",
        interactive=True,
        confirm=revise_after_prompt,
        timeout_seconds=60,
    ).change()

    assert result.reason_code == "approval.snapshot_changed"
    assert "确认期间" in result.message and "plan.approve" not in result.safe_actions
    assert result.run is not None
    assert result.run.state.phase == "awaiting_approval"
    contract = ChangeContract.model_validate_json(
        (started.run_dir / "change-contract.json").read_text(encoding="utf-8")
    )
    assert contract.contract_revision == 2
    assert not contract.approved


def test_change_rejects_approval_when_workspace_changes_during_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    runtime = SupervisorAgentRuntime(repo)
    started = runtime.start_change(
        repo,
        contract=_contract(),
        execution_plan=_execution_plan(),
    )

    def change_workspace_after_prompt(_: str) -> bool:
        (bound_repo(started.run_dir) / "src" / "example.py").write_text(
            "def value():\n    return 999\n",
            encoding="utf-8",
        )
        return True

    monkeypatch.setattr(
        driver_module,
        "ensure_change_provider_ready",
        lambda _: pytest.fail("Workspace 变化后不得启动 Worker"),
    )
    result = AgentChangeDriver(
        repo,
        repo,
        provider="claude",
        interactive=True,
        confirm=change_workspace_after_prompt,
        timeout_seconds=60,
    ).change()

    assert result.reason_code == "approval.snapshot_changed"
    assert result.run is not None
    assert result.run.state.phase == "awaiting_approval"
    with pytest.raises(ValueError, match="Workspace 已漂移"):
        runtime.approve(started.run_dir.name)
    contract = ChangeContract.model_validate_json(
        (started.run_dir / "change-contract.json").read_text(encoding="utf-8")
    )
    assert not contract.approved


def test_change_approval_prompt_includes_non_default_authority_and_plan_fields(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    private_path = "Q:" + "\\Users\\example\\private\\request.txt"  # repo-path-policy: allow-test-fixture
    contract = ChangeContract(
        task_id="task-detailed",
        allow_pending_risk_repair=True,
        goal=f"根据 {private_path} 修改支付重试",
        acceptance=["重复请求只产生一次扣款"],
        invariants=["账本记录保持唯一"],
        non_goals=["不更换支付 SDK"],
        authorized_risk_reviews=["payment"],
        side_effect_policy=ChangeSideEffectPolicy(
            database_schema_change=True,
            payment_or_funds_change=True,
        ),
        required_verification=["python -m pytest tests/payment"],
        authority_envelope=ChangeAuthorityEnvelope(
            allowed_paths=["src/payments/**", "tests/payment/**"],
            forbidden_paths=["src/payments/legacy/**"],
            max_changed_files=7,
            max_repair_rounds=2,
            max_auto_replans=1,
            max_review_rounds=3,
            max_verification_retries=2,
        ),
    )
    plan = ExecutionPlan(
        task_id="task-detailed",
        contract_revision=1,
        observed_facts=["支付重试当前生成新幂等键"],
        hypotheses=["重复扣款来自幂等键漂移"],
        implementation_strategy=["先固定幂等键，再补回归测试"],
        additional_checks=["git diff --check"],
        work_items=[
            ExecutionWorkItem(
                work_item_id="WI-01",
                objective="修复幂等键复用",
                likely_files=["src/payments/service.py"],
                verification=["python -m pytest tests/payment/test_retry.py"],
                risk_notes=["核对并发重试"],
            )
        ],
    )
    started = SupervisorAgentRuntime(repo).start_change(
        repo,
        contract=contract,
        execution_plan=plan,
    )

    snapshot = build_change_approval_snapshot(started)
    prompt = snapshot.prompt
    assert snapshot.contract_digest == contract.expected_approval_digest()
    assert "范围内风险返修：允许" in prompt
    assert "最终高风险交付仍需人工确认" in prompt

    assert private_path not in prompt
    assert "目标：根据 <redacted-path> 修改支付重试" in prompt
    for expected in (
        "必须保持：\n- 账本记录保持唯一",
        "不在本次范围：\n- 不更换支付 SDK",
        "最多修改文件数：7",
        "verification retry：2",
        "database_schema_change：允许",
        "public_api_change：禁止",
        "风险复核：\n- payment",
        "已确认事实：\n- 支付重试当前生成新幂等键",
        "待验证假设：\n- 重复扣款来自幂等键漂移",
        "实现策略：\n- 先固定幂等键，再补回归测试",
        "额外检查：\n- git diff --check",
        "候选文件：src/payments/service.py",
        "验证：python -m pytest tests/payment/test_retry.py",
        "风险说明：核对并发重试",
        "Execution Plan digest：",
    ):
        assert expected in prompt

    assert prompt.index("一、你正在批准什么") < prompt.index(
        "二、执行细节（不改变上述授权范围）"
    )
    assert prompt.index("二、执行细节（不改变上述授权范围）") < prompt.index(
        "三、绑定信息"
    )


def test_change_rejects_new_text_when_repository_has_active_run(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    started = SupervisorAgentRuntime(repo).start_change(
        repo,
        contract=_contract(),
        execution_plan=_execution_plan(),
    )

    result = AgentChangeDriver(
        repo,
        repo,
        provider="claude",
        timeout_seconds=60,
    ).change(text="再创建一个任务")

    assert result.reason_code == "change.active_run_exists"
    assert result.run is not None
    assert result.run.run_dir == started.run_dir
    assert len(list((repo / "runs").iterdir())) == 1


def test_concurrent_new_text_creates_one_run_and_rechecks_active_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    original_start_planning = SupervisorAgentRuntime.start_planning
    first_entered = threading.Event()
    release_first = threading.Event()
    calls: list[str] = []
    calls_lock = threading.Lock()

    def delayed_start_planning(
        runtime: SupervisorAgentRuntime,
        source_repo: Path,
        *,
        goal: str,
    ) -> AgentRun:
        with calls_lock:
            calls.append(goal)
            call_number = len(calls)
        if call_number == 1:
            first_entered.set()
            assert release_first.wait(timeout=5)
        return original_start_planning(runtime, source_repo, goal=goal)

    def stop_after_creation(
        driver: AgentChangeDriver,
        current: AgentRun,
    ) -> ChangeDriverResult:
        return ChangeDriverResult(
            run=current,
            outcome="completed",
            reason_code="test.created",
            message="测试已创建",
        )

    monkeypatch.setattr(
        SupervisorAgentRuntime,
        "start_planning",
        delayed_start_planning,
    )
    monkeypatch.setattr(AgentChangeDriver, "_drive", stop_after_creation)

    results: list[ChangeDriverResult] = []
    errors: list[BaseException] = []

    def invoke(text: str) -> None:
        try:
            results.append(
                AgentChangeDriver(
                    repo,
                    repo,
                    provider="claude",
                    timeout_seconds=60,
                ).change(text=text)
            )
        except BaseException as exc:  # pragma: no cover - 仅用于线程回收诊断
            errors.append(exc)

    first = threading.Thread(target=invoke, args=("第一个任务",))
    first.start()
    assert first_entered.wait(timeout=5)
    second = threading.Thread(target=invoke, args=("第二个任务",))
    second.start()
    second.join(timeout=5)
    assert not second.is_alive()
    release_first.set()
    first.join(timeout=10)

    assert not first.is_alive()
    assert errors == []
    assert calls == ["第一个任务"]
    assert sorted(result.reason_code for result in results) == [
        "change.repository_busy",
        "test.created",
    ]
    assert len(list((repo / "runs").iterdir())) == 1


@pytest.mark.parametrize("json_output,cleanup_failure", [(False, False), (True, False), (True, True)])
def test_change_stops_for_codex_interaction_that_requires_full_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    json_output: bool,
    cleanup_failure: bool,
) -> None:
    repo = _repo(tmp_path / "repo")
    runtime = SupervisorAgentRuntime(repo)
    started = runtime.start_change(
        repo,
        contract=_contract(),
        execution_plan=_execution_plan(),
    )
    runtime.approve(started.run_dir.name)
    stop_requested = threading.Event()
    from vega import provider_session
    from vega.run_lock import RunMutationBusyError

    close_attempted = threading.Event()
    original_save = provider_session.save_provider_sessions
    original_close = execution_module.close_pending_interactions
    close_results = []

    def save_before_unlock(run_dir, sessions):
        original_save(run_dir, sessions)
        if json_output and any(item.context_ref and item.status == "pending" for item in sessions.interactions):
            assert close_attempted.wait(5), "Driver 未在发布锁内尝试关闭请求"

    def close_at_publication(*args, **kwargs):
        try:
            if cleanup_failure and close_results:
                close_results.append("cleanup_failed")
                raise ValueError(f"清理失败：{fake_path} token={fake_secret}")
            result = original_close(*args, **kwargs)
        except RunMutationBusyError:
            close_results.append("busy")
            raise
        else:
            close_results.append(result)
            return result
        finally:
            close_attempted.set()

    monkeypatch.setattr(provider_session, "save_provider_sessions", save_before_unlock)
    monkeypatch.setattr(execution_module, "close_pending_interactions", close_at_publication)
    updates: list[InteractionPumpUpdate] = []
    events: list[str] = []
    fake_path = "Q:" + "\\Users\\example\\private\\config.json"  # repo-path-policy: allow-test-fixture
    fake_secret = "sk-change-fake-secret-123456"

    class InteractiveAdapter:
        def __init__(self, workspace: Path, **_: object) -> None:
            self.workspace = workspace

        def run_attempt(self, run: str, *, timeout_seconds: int) -> AgentRun:
            run_dir, state, plan, _ = load_agent_bundle(self.workspace, run)
            save_provider_sessions(
                run_dir,
                ProviderSessionState(
                    run_id=run,
                    handles={
                        "worker": ProviderSessionHandle(
                            provider="codex",
                            role="worker",
                            thread_id="thread-1",
                            owner="vega",
                            lifecycle="waiting_user",
                            sandbox="workspace-write",
                            approval_policy="on-request",
                            permissions_verified=True,
                            last_turn_id="turn-1",
                        )
                    },
                    interactions=[] if json_output else [
                        PendingInteraction(
                            interaction_id="request-1",
                            role_key="worker",
                            rpc_request_id="rpc-1",
                            method="item/commandExecution/requestApproval",
                            thread_id="thread-1",
                            turn_id="turn-1",
                            summary=(
                                "执行命令；需要核对 "
                                f"{fake_path} api_key={fake_secret}"
                            ),
                        )
                    ],
                ),
            )
            from vega.codex_approval_context import AppServerApprovals

            approvals = AppServerApprovals(run_dir, "worker", str(repo), None)
            if json_output:
                # JSON 分支仅发布最终请求，不能先让 Driver 看见临时请求再替换。
                approvals.record({"id": 99, "method": "item/commandExecution/requestApproval", "params": {
                    "threadId": "thread-1", "turnId": "turn-1", "itemId": "item-1",
                    "command": "echo DO_NOT_PERSIST_APPROVAL", "cwd": str(repo),
                }}, "thread-1", "turn-1")
            try:
                assert stop_requested.wait(2), "driver 没有在交互边界请求停止"
            finally:
                approvals.close()
            return AgentRun(
                run_dir=run_dir,
                state=AgentState.model_validate(
                    {
                        **state.model_dump(mode="json"),
                        "phase": "needs_human",
                        "allowed_actions": ["human"],
                    }
                ),
                plan=plan,
            )

    class StaticRecovery:
        def __init__(self, workspace: Path) -> None:
            assert workspace == repo

        def stop(self, run: str, *, reason: str) -> None:
            assert run == started.run_dir.name
            assert reason
            stop_requested.set()
            raise ValueError(
                f"停止失败：{fake_path} token={fake_secret}"
            )

    monkeypatch.setattr(
        execution_module,
        "SupervisorAgentProviderAdapter",
        InteractiveAdapter,
    )
    monkeypatch.setattr(
        driver_module,
        "ensure_change_provider_ready",
        lambda _: None,
    )
    monkeypatch.setattr(
        execution_module,
        "SupervisorAgentRecovery",
        StaticRecovery,
    )

    if json_output:
        monkeypatch.chdir(repo)
        monkeypatch.setattr("builtins.input", lambda *args: pytest.fail("JSON 不得读取 stdin"))
        monkeypatch.setattr("typer.prompt", lambda *args, **kwargs: pytest.fail("JSON 不得询问"))
        result = CliRunner().invoke(app, ["change", "--worker-permissions", "ask", "--json"])
        payload = json.loads(result.stdout)
        assert payload["reason_code"] == "provider.interaction_requires_advanced_response"
        assert result.exit_code == 2 and result.stderr == ""
        assert "DO_NOT_PERSIST_APPROVAL" not in result.output
        assert fake_path not in result.output and fake_secret not in result.output
        pending = load_provider_sessions(started.run_dir).interactions[0]
        assert pending.response is None
        if cleanup_failure:
            assert pending.status == "pending"
            assert close_results == ["busy", "cleanup_failed"]
            assert "待响应请求关闭未确认" in payload["message"]
        else:
            assert pending.status == "closed"
            assert close_results == ["busy", 1]
        assert "停止请求未确认" in payload["message"]
        assert not list((started.run_dir / ".provider-approvals").glob("*.json"))
        return

    result = AgentChangeDriver(
        repo,
        repo,
        provider="codex",
        worker_permissions="ask",
        interactive=True,
        interaction_reporter=updates.append,
        event_reporter=events.append,
        timeout_seconds=60,
    ).change()

    assert result.reason_code == "provider.interaction_requires_advanced_response"
    assert result.run is not None
    assert result.safe_actions == tuple(driver_module.explain_selected_run(result.run).safe_actions)
    assert load_provider_sessions(result.run.run_dir).interactions[0].status == "closed"
    assert [update.status for update in updates] == ["attention"]
    visible = repr([result.message, updates, events])
    assert fake_path not in visible
    assert fake_secret not in visible
    assert "<redacted-path>" in visible
    assert "[REDACTED]" in visible


def test_change_message_redaction_preserves_urls_and_api_routes() -> None:
    message = (
        "访问 https://example.test/api/v1 和 /v1/users/123；"
        "日志位于 /tmp/vega/private.log、/workspace/project/run.log、"
        "/mnt/secret/cache、/opt/local/config"
    )

    safe = execution_module.redact_change_message(message)

    assert "https://example.test/api/v1" in safe
    assert "/v1/users/123" in safe
    for path in (
        "/tmp/vega/private.log",
        "/workspace/project/run.log",
        "/mnt/secret/cache",
        "/opt/local/config",
    ):
        assert path not in safe
    assert safe.count("<redacted-path>") == 4


def test_stop_request_closes_pending_provider_interactions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path
    run_dir = workspace / "runs" / "agent-run"
    run_dir.mkdir(parents=True)
    save_provider_sessions(
        run_dir,
        ProviderSessionState(
            run_id=run_dir.name,
            handles={
                "worker": ProviderSessionHandle(
                    provider="codex",
                    role="worker",
                    thread_id="thread-1",
                    owner="vega",
                    lifecycle="waiting_user",
                    permissions_verified=True,
                    last_turn_id="turn-1",
                )
            },
            interactions=[
                PendingInteraction(
                    interaction_id="request-1",
                    role_key="worker",
                    rpc_request_id="rpc-1",
                    method="item/commandExecution/requestApproval",
                    thread_id="thread-1",
                    turn_id="turn-1",
                    summary="命令执行",
                )
            ],
        ),
    )

    class StaticRecovery:
        def __init__(self, actual_workspace: Path) -> None:
            assert actual_workspace == workspace

        def stop(self, run: str, *, reason: str) -> None:
            assert run == run_dir.name
            assert reason

    monkeypatch.setattr(
        execution_module,
        "SupervisorAgentRecovery",
        StaticRecovery,
    )

    assert execution_module._request_stop(
        workspace,
        run_dir.name,
        "Provider 请求缺少完整权限上下文",
        None,
    )
    assert load_provider_sessions(run_dir).interactions[0].status == "closed"


@pytest.mark.parametrize("interrupt", [False, True])
def test_complete_approval_wait_can_stop_without_stdin_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: bool,
) -> None:
    from vega.agent_cli_interaction import TerminalApprovalPrompt
    from vega.codex_approval_context import AppServerApprovals

    repo = _repo(tmp_path / "repo")
    current = SupervisorAgentRuntime(repo).start_change(
        repo, contract=_contract(), execution_plan=_execution_plan(),
    )
    save_provider_sessions(current.run_dir, ProviderSessionState(
        run_id=current.run_dir.name, handles={"worker": ProviderSessionHandle(
            provider="codex", role="worker", owner="vega", thread_id="thread-1",
            last_turn_id="turn-1", permissions_verified=True, lifecycle="active",
        )},
    ))
    approvals = AppServerApprovals(current.run_dir, "worker", str(repo), None)
    approvals.record({"id": 99, "method": "item/commandExecution/requestApproval", "params": {
        "threadId": "thread-1", "turnId": "turn-1", "itemId": "item-1",
        "command": "echo DO_NOT_PERSIST_APPROVAL", "cwd": str(repo),
    }}, "thread-1", "turn-1")
    stopped, exited = threading.Event(), threading.Event()
    updates = []

    class Recovery:
        def __init__(self, workspace):
            assert workspace == repo

        def stop(self, run, *, reason):
            stopped.set()
            assert exited.wait(2), "停止必须确认后台 operation 已退出"

    class Prompt(TerminalApprovalPrompt):
        def poll_approval(self, interaction, context):
            assert threading.current_thread() is threading.main_thread()
            if self.shown is None:
                self.shown = (interaction.interaction_id, interaction.context_digest)
                return None
            if interrupt:
                raise KeyboardInterrupt
            assert execution_module._request_stop(repo, current.run_dir.name, "用户停止", None)
            return None

    def operation():
        try:
            assert stopped.wait(2), "完整 pending 应等待用户，而非失败或无限等待"
            return current
        finally:
            approvals.close()
            exited.set()

    monkeypatch.setattr(execution_module, "SupervisorAgentRecovery", Recovery)
    prompt = Prompt(updates.append)
    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            execution_module.run_provider_operation(
                repo, current, "codex", operation, interaction_reporter=prompt, event_reporter=None,
            )
    else:
        assert execution_module.run_provider_operation(
            repo, current, "codex", operation, interaction_reporter=prompt, event_reporter=None,
        ) is current
    assert stopped.is_set() and exited.is_set() and prompt.shown is None
    assert updates and all(update.status == "waiting" for update in updates)
    pending = load_provider_sessions(current.run_dir).interactions[0]
    assert pending.status == "closed" and pending.response is None
    assert not list((current.run_dir / ".provider-approvals").glob("*.json"))
    assert "DO_NOT_PERSIST_APPROVAL" not in repr(updates)


def test_change_json_never_reads_stdin_without_active_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(app, ["change", "--json"])

    assert result.exit_code == 2, result.output
    payload = json.loads(result.output)
    assert payload == {
        "schema_version": 1,
        "run_id": None,
        "phase": None,
        "effective_phase": None,
        "recorded_phase": None,
        "outcome": "attention_required",
        "reason_code": "change.no_active_run",
        "message": "当前仓库没有未完成 ChangeRun，也没有可恢复的 Task Card。",
        "safe_actions": ["change <TEXT>", "start"],
    }

    runtime = SupervisorAgentRuntime(repo)
    started = runtime.start_change(repo, contract=_contract(), execution_plan=_execution_plan())
    for output_mode in (["--json"], []):
        rejected = CliRunner().invoke(app, ["change", "互斥输入", "--run", started.run_dir.name, *output_mode])
        assert rejected.exit_code == 1, rejected.output
        assert "TEXT、--run 与 --task 必须且只能选择一种输入方式" in rejected.output
        if output_mode:
            rejected_payload = json.loads(rejected.stdout)
            assert rejected_payload["reason_code"] == "change.request_failed"
            assert rejected_payload["current_state"]["reason_code"] == "approval.contract_required"
    runtime.start_change(repo, contract=_contract(), execution_plan=_execution_plan())
    ambiguous = CliRunner().invoke(app, ["change", "--json"])
    assert ambiguous.exit_code == 2, ambiguous.output
    assert json.loads(ambiguous.stdout)["run_id"] is None
    assert json.loads(ambiguous.stdout)["reason_code"] == "change.multiple_active_runs"

    fake_path = "Q:" + "\\Users\\example\\private\\error.log"  # repo-path-policy: allow-test-fixture
    fake_secret = "sk-change-json-fake-secret-123456"

    def fail_change(*_: object, **__: object) -> None:
        raise ValueError(f"读取 {fake_path} 失败，api_key={fake_secret}")

    monkeypatch.setattr(change_cli_module.AgentChangeDriver, "change", fail_change)
    failed = CliRunner().invoke(app, ["change", "--json"])
    assert failed.exit_code == 1
    error_payload = json.loads(failed.output)
    assert fake_path not in failed.output
    assert fake_secret not in failed.output
    assert error_payload["message"] == "读取 <redacted-path> 失败，api_key=[REDACTED]"
    assert error_payload["run_id"] is None
    assert error_payload["phase"] is error_payload["recorded_phase"] is error_payload["effective_phase"] is None
    assert "current_state" not in error_payload


def test_change_implicit_task_card_requires_confirmation_before_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    task = repo / ".vega" / "tasks" / "2026-09" / "handoff.md"
    task.parent.mkdir(parents=True)
    task.write_text("测试占位\n", encoding="utf-8")
    monkeypatch.setattr(
        task_card_module,
        "discover_handoff_task_cards",
        lambda _: [task],
    )
    driver = AgentChangeDriver(
        repo,
        repo,
        provider="claude",
        interactive=False,
        timeout_seconds=60,
    )

    result = driver.change()

    assert result.reason_code == "handoff.confirmation_required"
    assert result.run is None
    assert "2026-09/handoff.md" in result.message


class _StaticRunner:
    def __init__(self, output: str) -> None:
        self.output = output

    def run(self, *_: object, **__: object) -> RunnerResult:
        return RunnerResult(status="success", output=self.output)


def _proposal_for_run(run_dir: Path) -> PlanningProposal:
    request = json.loads(
        (run_dir / "planning-request.json").read_text(encoding="utf-8")
    )
    metadata = json.loads(
        (run_dir / "agent-run.json").read_text(encoding="utf-8")
    )
    repo = Path(metadata["repo_path"])
    return PlanningProposal(
        task_id=request["task_id"],
        user_goal=request["user_goal"],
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
            goal=request["user_goal"],
            acceptance=["示例函数返回 2"],
            non_goals=["不修改无关模块"],
            verification_suggestions=["python -m pytest -q"],
            authority_envelope=ChangeAuthorityEnvelope(
                allowed_paths=["src/**", "tests/**"],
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


def _contract() -> ChangeContract:
    return ChangeContract(
        task_id="task-change",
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
        task_id="task-change",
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


def _repo(path: Path, *, policy_enabled: bool = False) -> Path:
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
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
    (path / ".vega.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "verification:",
                "  commands:",
                "    - python -m pytest -q",
                "scope:",
                "  allowed_paths:",
                "    - src/**",
                "    - tests/**",
                "  forbidden_paths: []",
                "risk:",
                "  required_reviews: []",
                "approval:",
                "  bounded:",
                f"    enabled: {str(policy_enabled).lower()}",
                "    policy_id: low-risk-v1",
                "    allowed_paths:",
                "      - src/**",
                "      - tests/**",
                "    max_changed_files: 4",
                "    max_work_items: 2",
                "    max_repair_rounds: 1",
                "    max_auto_replans: 0",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(path, "add", ".")
    _git(path, "commit", "-m", "初始化测试仓库")
    return path.resolve()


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


def test_verification_retry_keeps_driver_timeout(tmp_path):
    driver = AgentChangeDriver(tmp_path, tmp_path, timeout_seconds=60)
    retry = driver._verification_retry("codex")
    assert retry.timeout_seconds == 60
    assert retry.loop_runtime.timeout_seconds == 60


@pytest.mark.parametrize("drift", [False, True])
def test_change_unresolved_decisions(tmp_path, monkeypatch, drift):
    repo = _repo(tmp_path / "repo", policy_enabled=True)
    monkeypatch.chdir(repo)
    runtime = SupervisorAgentRuntime(repo)
    plan = _execution_plan()
    question = "导出时按下单日还是付款日统计？"
    plan.unresolved_decisions = [
        question + "\n\x1b[31m\u202e /home/example-private/file",  # repo-path-policy: allow-test-fixture
        "是否包含退款？" + "长" * 1000,
        "第三项", "第四项",
    ]
    started = runtime.start_change(repo, contract=_contract(), execution_plan=plan)
    run = started.run_dir.name
    if drift:
        (bound_repo(started.run_dir) / "src" / "example.py").write_text("drift", encoding="utf-8")
    runner = CliRunner()
    for name in ("status", "explain", "change"):
        args = [name, "--run", run]
        if name == "change":
            args.extend(["--provider", "claude"])
        result = runner.invoke(app, [*args, "--json"])
        assert result.exit_code == (2 if name == "change" else 0), result.output
        data = json.loads(result.stdout)
        detail = data.get("explanation", data)
        assert "plan.approve" not in detail["safe_actions"]
        message = detail["message" if name == "change" else "reason"]
        if drift:
            assert question not in message and "Workspace" in message
        else:
            assert detail["safe_actions"][0] == "plan.revise"
            assert question in message and "是否包含退款" in message and "修订" in message
            assert len(message) < 600 and "第四项" not in message
            assert not any(value in message for value in ("example-private", "\x1b", "\u202e", "\n"))
            shown = runner.invoke(app, args)
            assert shown.exit_code == result.exit_code, shown.output
            assert question in shown.output and "vega approve" not in shown.output
    if not drift:
        driver = AgentChangeDriver(repo, repo, provider="claude", interactive=True,
                                   confirm=lambda _: pytest.fail("存在未决问题时不应询问批准"))
        assert driver.change(run=run).exit_code == 2
        bounded = AgentChangeDriver(repo, repo, provider="claude", approval="bounded").change(run=run)
        assert bounded.reason_code == "approval.bounded_rejected" and question in bounded.message
        assert "bounded_approval_rejected" in (started.run_dir / "trace.jsonl").read_text(encoding="utf-8")
        with pytest.raises(ValueError, match="未解决决策"):
            runtime.approve(run, actor="user")
    assert load_agent_bundle(repo, run)[1].phase == "awaiting_approval"
