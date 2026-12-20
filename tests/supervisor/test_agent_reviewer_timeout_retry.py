from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime
from types import SimpleNamespace
from pathlib import Path

import pytest

import vega.agent_reviewer_timeout_retry as reviewer_timeout_retry
from vega.agent_change_control import change_budget_snapshot, retry_integration_attempts
from vega.agent_change_contract import (
    ChangeAuthorityEnvelope,
    ChangeContract,
    ExecutionPlan,
    ExecutionWorkItem,
)
from vega.agent_contract import (
    AgentObservation,
    AgentPlan,
    AgentState,
    AgentWorkItem,
    approve_plan,
)
from vega.agent_persistence import load_agent_checkpoint, read_agent_trace
from vega.agent_provider_adapter import SupervisorAgentProviderAdapter
from vega.agent_provider_factory import ensure_reviewer_runner
from vega.agent_routing import decide_next_action
from vega.agent_runtime import SupervisorAgentRuntime
from vega.claude_code_runner import ClaudeCodeRunner
from vega.codex_app_server_runner import CodexAppServerRunner
from vega.execution_control import ExecutionController, RunnerExecutionContext, find_execution_records
from vega.finish_runtime import FinishRuntime
from vega.loop_runtime import LoopAutomationRuntime
from vega.project_config import ProjectConfig
from vega.runner import RunnerResult


def test_acceptance_rejects_failed_verification_before_workspace_capture(tmp_path, monkeypatch):
    state = AgentState(run_id="parent", task_id="task", repository_id="repo", run_kind="change",
        execution_protocol=2, phase="needs_human", active_candidate_sha="a" * 40, accepted_checkpoint_sha="d" * 40,
        contract_revision=1, execution_plan_revision=1, approved_contract_digest="c" * 64)
    contract = ChangeContract(task_id="task", goal="修复", acceptance=["正确"], required_verification=["check"],
                              authority_envelope=ChangeAuthorityEnvelope(allowed_paths=["sample.py"]))
    child = SimpleNamespace(automation_mode="assist", status="needs_human", current_iteration=1, max_iterations=2,
        iterations=[SimpleNamespace(lifecycle="completed", reviewer_status="success", verification_status="failed")])
    monkeypatch.setattr(reviewer_timeout_retry, "load_agent_bundle", lambda *_: (tmp_path, state, None, {}))
    monkeypatch.setattr(reviewer_timeout_retry, "load_change_run_context", lambda *_: SimpleNamespace(contract=contract))
    monkeypatch.setattr(reviewer_timeout_retry, "require_child_quiescent", lambda *_: None)
    monkeypatch.setattr(reviewer_timeout_retry, "require_change_verification_retry_budget", lambda *_: None)
    monkeypatch.setattr(reviewer_timeout_retry, "_require_review_budget", lambda *_: None)
    monkeypatch.setattr(reviewer_timeout_retry, "reactivate_current_work_item", lambda *_: None)
    monkeypatch.setattr(reviewer_timeout_retry, "require_executable_work_item", lambda *_: AgentWorkItem(work_item_id="W1", objective="修复", external_side_effects="none"))
    monkeypatch.setattr(reviewer_timeout_retry, "bound_repo", lambda *_: tmp_path)
    monkeypatch.setattr(reviewer_timeout_retry, "require_verification_commands_preflight", lambda *_: None)
    monkeypatch.setattr(reviewer_timeout_retry, "_reviewer_timeout_checkpoint", lambda *_: SimpleNamespace(failed_attempts=["child"]))
    monkeypatch.setattr(reviewer_timeout_retry, "resolve_run_dir", lambda *_: tmp_path)
    monkeypatch.setattr(reviewer_timeout_retry, "load_child_state", lambda *_: child)
    monkeypatch.setattr(reviewer_timeout_retry, "capture_bound_workspace", lambda *_: pytest.fail("明显不符不得采集 Workspace"))
    with pytest.raises(ValueError, match="Core child 不是可自动恢复"):
        reviewer_timeout_retry.prepare_reviewer_timeout_source(tmp_path, "parent", acceptance=True)


class _Worker:
    def __init__(self, second_target: str = "src/one.py") -> None:
        self.second_target = second_target
        self.prompts: list[str] = []
        self.calls = 0

    def run(
        self,
        prompt: str,
        repo_path: Path,
        *,
        sandbox: str,
        timeout_seconds: int,
        execution_context: RunnerExecutionContext | None = None,
    ) -> RunnerResult:
        self.prompts.append(prompt)
        assert sandbox == "workspace-write"
        assert execution_context is not None
        controller = ExecutionController(execution_context)
        controller.prepare(["fake-worker"], timeout_seconds)
        target = repo_path / (self.second_target if self.calls else "src/one.py")
        self.calls += 1
        target.write_text(
            f"value = {self.calls}\n",
            encoding="utf-8",
            newline="\n",
        )
        controller.finish("success", reason=None, returncode=0)
        return RunnerResult(
            status="success",
            output=json.dumps(
                {
                    "claimed_status": "completed",
                    "summary": "当前 Work Item 已修改",
                    "tests_claimed": [],
                    "remaining_questions": [],
                },
                ensure_ascii=False,
            ),
            command=["fake-worker"],
        )


class _Reviewer:
    def __init__(self, outcomes: list[str]) -> None:
        self.outcomes = outcomes
        self.calls = 0
        self.prompts: list[str] = []
        self.findings: list[dict[str, str | int]] = []
        self.timeouts: list[int] = []

    def run(
        self,
        prompt: str,
        repo_path: Path,
        *,
        sandbox: str,
        timeout_seconds: int,
        execution_context: RunnerExecutionContext | None = None,
    ) -> RunnerResult:
        self.prompts.append(prompt)
        self.timeouts.append(timeout_seconds)
        del repo_path
        assert sandbox == "read-only"
        assert execution_context is not None
        outcome = self.outcomes[min(self.calls, len(self.outcomes) - 1)]
        self.calls += 1
        reason = outcome if outcome in {"acceptance_missing", "legacy"} else None
        verdict = "needs_human" if reason else "approve"
        if outcome == "request_changes":
            verdict = "request_changes"
        if reason is not None or outcome == "request_changes":
            outcome = "success"
        controller = ExecutionController(execution_context)
        controller.prepare(["fake-reviewer"], timeout_seconds)
        controller.finish(
            outcome,
            reason=None if outcome == "success" else f"模拟 {outcome}",
            returncode=0 if outcome == "success" else None,
        )
        if outcome != "success":
            return RunnerResult(
                status=outcome,
                output="",
                error=f"模拟 {outcome}",
                command=["fake-reviewer"],
            )
        reviewed_files = _reviewed_files(prompt, execution_context)
        return RunnerResult(
            status="success",
            output=json.dumps(
                {
                    "verdict": verdict,
                    **({"needs_human_reason": "acceptance_missing"} if reason == "acceptance_missing" else {}),
                    "summary": "当前 Candidate 未发现阻断问题",
                    "findings": self.findings if verdict != "approve" else [],
                    "reviewed_files": reviewed_files,
                    "checked_items": ["scope", "tests"],
                },
                ensure_ascii=False,
            ),
            command=["fake-reviewer"],
        )


def test_change_timeout_reaches_repair_retry_and_integration_review(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import vega.agent_change_driver as driver
    import vega.agent_provider_adapter as adapter
    import vega.agent_provider_factory as provider_factory
    from vega.cli_entrypoint import app

    workspace, approved = _approved_change(tmp_path)
    assert retry_integration_attempts("reviewer_timeout", approved.run_dir, approved.state, approved.plan) == 2
    worker = _Worker()
    reviewer = _Reviewer(["request_changes", "timed_out", "success", "success"])
    reviewer.findings = [{
        "severity": "major", "file": "src/one.py", "line": 1,
        "title": "修正返回值", "evidence": "当前修改未达到预期值",
    }]

    class FixtureReviewer:
        def __new__(cls, *args, **kwargs):
            return reviewer

    monkeypatch.chdir(workspace)
    monkeypatch.setattr(driver, "ensure_change_provider_ready", lambda _: None)
    monkeypatch.setattr(adapter, "worker_runner", lambda *a, **kw: worker)
    monkeypatch.setattr(provider_factory, "CodexAppServerRunner", FixtureReviewer)

    result = CliRunner().invoke(app, [
        "change", "--run", approved.run_dir.name, "--worker-permissions", "ask", "--timeout", "123", "--json",
    ])
    assert result.exit_code == 0, result.output
    assert worker.calls == 2
    assert reviewer.timeouts == [123, 123, 123, 123]
    assert reviewer.prompts[-1].startswith("# Vega 最终集成审查")
    assert all("触发条件、实得与预期" in prompt for prompt in reviewer.prompts)
    assert all("缺必要实测不得 approve" in prompt for prompt in reviewer.prompts)
    assert "acceptance_missing" in reviewer.prompts[-1]
    assert all(prompt.startswith("# 任务：隔离代码审查") for prompt in reviewer.prompts[:-1])
    [integration] = (approved.run_dir / "integration-reviews").glob("*.json")
    assert json.loads(integration.read_bytes())["status"] == "approve"
    status = CliRunner().invoke(app, ["status", "--run", approved.run_dir.name, "--json"])
    assert status.exit_code == 0, status.output
    assert json.loads(status.output)["commit_recommended"] is True
    deadlines: dict[str, list[float]] = {}
    for run_dir in (workspace / "runs").iterdir():
        for record in find_execution_records(run_dir):
            lease = record.lease
            seconds = (
                datetime.fromisoformat(lease.deadline) - datetime.fromisoformat(lease.started_at)
            ).total_seconds()
            deadlines.setdefault(lease.step, []).append(seconds)
    assert deadlines["reviewer"] == [123, 123, 123, 123]
    assert deadlines["worker"] == [123, 123]
    assert deadlines["verification"] == [55, 55, 55]


@pytest.mark.parametrize(
    ("work_item_count", "first_failure", "later_timeout"),
    [pytest.param(1, False, False, id="1-False"), pytest.param(2, False, False, id="2-False"),
     pytest.param(1, True, False, id="repair-before-timeout"),
     pytest.param(2, False, True, id="second-item-timeout")],
)
def test_timeout_retries_once(
    tmp_path: Path,
    work_item_count: int,
    first_failure: bool,
    later_timeout: bool,
) -> None:
    # 读取源码而非导入，避免两次同长度写入命中 Python 字节码缓存。
    verification = (
        'python -c "from pathlib import Path; exec(Path(\'src/one.py\').read_text()); assert value == 2"'
        if first_failure else "python -m compileall -q src"
    )
    second_target = "src/two.py" if later_timeout else "src/one.py"
    workspace, approved = _approved_change(
        tmp_path, work_item_count=work_item_count, verification=verification, second_target=second_target,
    )
    contract_before = (approved.run_dir / "change-contract.json").read_bytes()
    reviewer = _Reviewer(
        (["success"] if first_failure or later_timeout else []) + ["timed_out", "success", "success"]
    )
    worker = _Worker(second_target)
    loop = LoopAutomationRuntime(workspace, reviewer_runner=reviewer)

    result = SupervisorAgentProviderAdapter(
        workspace,
        worker_runner=worker,
        loop_runtime=loop,
        finish_runtime=FinishRuntime(workspace),
    ).run(approved.run_dir.name, timeout_seconds=60)

    assert result.state.phase == "completed"
    assert result.state.terminal_status == "ready_to_commit"
    assert worker.calls == work_item_count + int(first_failure)
    needs_integration = work_item_count == 2 or first_failure
    assert reviewer.calls == (4 if needs_integration else 2)
    integration_reviews = list((result.run_dir / "integration-reviews").glob("*.json"))
    assert len(integration_reviews) == int(needs_integration)
    assert all(item.status == "completed" for item in result.plan.work_items)
    trace = read_agent_trace(result.run_dir / "trace.jsonl")
    retry_events = [
        item for item in trace if item["event"] == "verification_retry_committed"
    ]
    assert len(retry_events) == 1
    operation = json.loads(
        next(
            path
            for path in (result.run_dir / "operations").glob("*.json")
            if json.loads(path.read_text(encoding="utf-8")).get("retry_reason")
            == "reviewer_timeout"
        ).read_text(encoding="utf-8")
    )
    assert operation["reviewer_retry_attempt"] == 1
    if later_timeout:
        dispatches = [row for row in trace if row["event"] == "worker_dispatch_committed"]
        assert len(dispatches) == 2
        assert operation["child_run"] == dispatches[-1]["child_run"]
        assert operation["source_operation_id"] == dispatches[-1]["operation_id"]
        [integration] = integration_reviews
        review = json.loads(integration.read_text(encoding="utf-8"))
        assert review["status"] == "approve"
        assert review["candidate_sha"] == operation["candidate_sha"] == result.state.accepted_checkpoint_sha
        assert review["batches"][0]["files"] == ["src/one.py", "src/two.py"]
    assert result.state.active_candidate_sha is None
    assert (result.run_dir / "change-contract.json").read_bytes() == contract_before
    if first_failure:
        dispatches = [row for row in trace if row["event"] == "worker_dispatch_committed"]
        children = [row["child_run"] for row in dispatches]
        assert len(children) == len(set(children)) == 2
        assert operation["child_run"] == retry_events[0]["child_run"] == children[-1]
        assert operation["source_operation_id"] == dispatches[-1]["operation_id"]
        observations = [AgentObservation.model_validate_json(path.read_text(encoding="utf-8"))
                        for path in (result.run_dir / "observations").glob("*.json")]
        first = next(obs for obs in observations if obs.operation_id == dispatches[0]["operation_id"])
        latest = next(obs for obs in observations if obs.operation_id == dispatches[-1]["operation_id"])
        assert first.child_run == children[0] and first.verification == "failed"
        assert latest.child_run == children[-1] and latest.verification == "passed"
        assert latest.reviewer_runner_status == "timed_out"
        candidate_refs = [ref for ref in latest.evidence_refs if ref.startswith("candidates/")]
        assert len(candidate_refs) == 1
        candidate = json.loads((result.run_dir / candidate_refs[0]).read_text(encoding="utf-8"))
        assert candidate["candidate_sha"] == operation["candidate_sha"]
        assert candidate["operation_id"] == dispatches[-1]["operation_id"]
        checkpoint = load_agent_checkpoint(
            result.run_dir / "checkpoints" / f"{result.state.latest_checkpoint_id}.json"
        )
        assert checkpoint.failed_attempts == children
        contract = ChangeContract.model_validate_json(contract_before)
        budget = change_budget_snapshot(result.run_dir, result.state, contract)
        assert budget.worker_attempts_used == 2
        assert budget.repair_rounds_used == 1
        assert budget.verification_retries_used == 1
        assert budget.auto_replans_used == 0
        assert budget.max_repair_rounds == contract.authority_envelope.max_repair_rounds
        assert budget.max_verification_retries == 1


def test_later_timeout_rejects_mismatched_evidence_and_overlapping_history(tmp_path: Path) -> None:
    from vega.agent_verification_retry import SupervisorAgentVerificationRetry

    workspace, approved = _approved_change(tmp_path, work_item_count=2)
    worker = _Worker()
    reviewer = _Reviewer(["success", "timed_out"])
    loop = LoopAutomationRuntime(workspace, reviewer_runner=reviewer)
    run = approved.run_dir.name
    blocked = SupervisorAgentProviderAdapter(
        workspace, worker_runner=worker, loop_runtime=loop,
    ).run(run, timeout_seconds=60)
    assert blocked.state.phase == "needs_human" and blocked.state.current_work_item == "WI-02"
    source = reviewer_timeout_retry.prepare_reviewer_timeout_source(workspace, run)
    observation = blocked.run_dir / f"observations/{source.source_observation.observation_id}.json"
    child = source.child_dir / "state.json"
    for path, field, value, reason in (
        (observation, "changed_files", ["src/one.py", "src/two.py"], "Observation 不满足"),
        (child, "initial_head_sha", "a" * 40, "Core 比较基线"),
        (child, "comparison_base_sha", "b" * 40, "Core 比较基线"),
        (child, "comparison_paths", ["src/two.py"], "Core 比较基线"),
    ):
        original = path.read_bytes()
        path.write_text(json.dumps({**json.loads(original), field: value}), encoding="utf-8")
        with pytest.raises(ValueError, match=reason):
            reviewer_timeout_retry.prepare_reviewer_timeout_source(workspace, run)
        path.write_bytes(original)

    retry = SupervisorAgentVerificationRetry(workspace, loop_runtime=loop, timeout_seconds=60)
    with pytest.raises(ValueError, match="无法可靠归因"):
        retry.run(run, retry_reason="reviewer_timeout")
    assert worker.calls == reviewer.calls == 2
    assert not any(row["event"] == "verification_retry_committed"
                   for row in read_agent_trace(blocked.run_dir / "trace.jsonl"))


def test_run_attempt_recovers_timeout_without_starting_next_worker(tmp_path: Path) -> None:
    workspace, approved = _approved_change(tmp_path, work_item_count=2)
    worker = _Worker()
    reviewer = _Reviewer(["timed_out", "success"])
    adapter = SupervisorAgentProviderAdapter(
        workspace, worker_runner=worker,
        loop_runtime=LoopAutomationRuntime(workspace, reviewer_runner=reviewer, timeout_seconds=73),
        finish_runtime=FinishRuntime(workspace),
    )
    result = adapter.run_attempt(approved.run_dir.name, timeout_seconds=60)
    assert result.state.phase == "ready" and result.state.current_work_item == "WI-02"
    assert [item.status for item in result.plan.work_items] == ["completed", "pending"]
    assert worker.calls == 1 and reviewer.calls == 2
    assert reviewer.timeouts == [73, 73]
    trace = read_agent_trace(result.run_dir / "trace.jsonl")
    assert sum(row["event"] == "worker_dispatch_committed" for row in trace) == 1
    assert sum(row["event"] == "verification_retry_committed" for row in trace) == 1


@pytest.mark.parametrize(
    ("runner_status", "retry_attempt", "expected_reason_code"),
    [
        ("timed_out", 0, "review.runner_timed_out"),
        ("timed_out", 1, "review.retry_exhausted"),
        ("error", 0, "gate.review.blocked"),
        ("stopped", 0, "gate.review.blocked"),
        # 集成 Reviewer timeout 不会覆盖 Core child 的成功 runner 状态。
        ("success", 0, "gate.review.blocked"),
    ],
)
def test_only_first_core_reviewer_timeout_is_retryable(
    runner_status: str,
    retry_attempt: int,
    expected_reason_code: str,
) -> None:
    observation = AgentObservation(
        observation_id=f"obs-{runner_status}-{retry_attempt}",
        work_item_id="WI-01",
        child_run="child-01",
        operation_id="operation-01",
        machine_summary="Reviewer 结果需要路由",
        workspace_fingerprint="1" * 64,
        authority="machine_reconcile",
        operation_started=True,
        workspace_explained=True,
        external_side_effects="none",
        verification="passed",
        risk="passed",
        review="blocked",
        reviewer_runner_status=runner_status,  # type: ignore[arg-type]
        reviewer_retry_attempt=retry_attempt,
    )

    decision = decide_next_action(_approved_plan(), observation)

    assert decision.selected_action == "human"
    assert decision.reason_code == expected_reason_code


def test_unconfirmed_reviewer_termination_is_not_quiescent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    review_dir = tmp_path / "review"
    review_dir.mkdir()
    (review_dir / "state.json").write_text(
        json.dumps(
            {
                "status": "needs_human",
                "current_step": "timed_out",
                "runner_status": "timed_out",
                "verdict": "needs_human",
            }
        ),
        encoding="utf-8",
    )
    record = SimpleNamespace(
        lease=SimpleNamespace(
            step="reviewer",
            iteration=1,
            status="timed_out",
            termination_unconfirmed=True,
        )
    )
    monkeypatch.setattr(
        reviewer_timeout_retry,
        "resolve_run_dir",
        lambda workspace, run: review_dir,
    )
    monkeypatch.setattr(
        reviewer_timeout_retry,
        "find_execution_records",
        lambda child_dir: [record],
    )

    with pytest.raises(ValueError, match="终止未确认"):
        reviewer_timeout_retry._require_review_execution_quiescent(
            tmp_path,
            tmp_path / "child",
            1,
            "review-run",
        )


@pytest.mark.parametrize(
    ("provider", "runner_type"),
    [
        ("codex", CodexAppServerRunner),
        ("claude", ClaudeCodeRunner),
    ],
)
def test_retry_role_is_independent(
    tmp_path: Path,
    provider: str,
    runner_type: type[object],
) -> None:
    workspace = tmp_path / "w"
    workspace.mkdir()
    loop = LoopAutomationRuntime(workspace)
    state = AgentState(
        run_id="agent-role",
        task_id="task-role",
        repository_id="repo@example",
        run_kind="change",
        phase="needs_human",
        goal_revision=1,
        plan_revision=1,
        approved_plan_digest="a" * 64,
        contract_revision=1,
        approved_contract_digest="b" * 64,
        execution_plan_revision=1,
        accepted_checkpoint_sha="c" * 40,
        current_work_item="WI-01",
    )
    role = "reviewer:WI-01:candidate-123456789abc:retry-1"

    ensure_reviewer_runner(
        loop,
        ProjectConfig(),
        agent_run_dir=workspace,
        state=state,
        provider=provider,  # type: ignore[arg-type]
        persistent_session=True,
        role_key=role,
    )

    assert isinstance(loop.reviewer_runner, runner_type)
    assert loop.reviewer_runner.role_key == role


def _approved_change(
    tmp_path: Path,
    *, work_item_count: int = 1, max_verification_retries: int = 1,
    verification: str = "python -m compileall -q src", second_target: str = "src/one.py",
) -> tuple[Path, object]:
    repo = _repo(tmp_path / "repo")
    if verification != "python -m compileall -q src":
        config_path = repo / ".vega.yaml"
        config_path.write_text(config_path.read_text(encoding="utf-8").replace(
            "  commands:\n", "  commands:\n    - " + verification + "\n",
        ), encoding="utf-8")
        _git(repo, "add", ".vega.yaml")
        _git(repo, "commit", "-m", "测试：登记失败验证命令")
    workspace = tmp_path / "w"
    workspace.mkdir()
    runtime = SupervisorAgentRuntime(workspace)
    contract = ChangeContract(
        task_id="task-reviewer-timeout",
        goal="完成受控修改",
        acceptance=["目标文件按要求更新"],
        required_verification=["python -m compileall -q src"],
        authority_envelope=ChangeAuthorityEnvelope(
            allowed_paths=["src/**"],
            max_changed_files=len({"src/one.py", second_target}),
            max_review_rounds=4,
            max_verification_retries=max_verification_retries,
        ),
    )
    plan = ExecutionPlan(
        task_id=contract.task_id,
        contract_revision=1,
        work_items=[
            ExecutionWorkItem(
                work_item_id="WI-01",
                objective="更新 src/one.py",
                likely_files=["src/one.py"],
                verification=[verification],
            )
        ],
    )
    if work_item_count == 2:
        plan.work_items.append(ExecutionWorkItem(
            work_item_id="WI-02", objective=f"继续更新 {second_target}",
            likely_files=[second_target], depends_on=["WI-01"],
            verification=["python -m compileall -q src"],
        ))
    started = runtime.start_change(
        repo,
        contract=contract,
        execution_plan=plan,
    )
    return workspace, runtime.approve(started.run_dir.name, actor="user")


def _repo(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Vega Test")
    _git(path, "config", "user.email", "vega@example.invalid")
    (path / ".gitignore").write_text(".vega/\n__pycache__/\n", encoding="utf-8")
    (path / ".vega.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "scope:",
                "  allowed_paths:",
                "    - src/**",
                "verification:",
                "  commands:",
                "    - python -m compileall -q src",
                "  max_commands: 2",
                "  timeout_seconds: 55",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (path / "src").mkdir()
    (path / "src" / "__init__.py").write_text("", encoding="utf-8")
    for name in ("one.py", "two.py"):
        (path / "src" / name).write_text("value = 0\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "测试：初始化仓库")
    return path


def _reviewed_files(
    prompt: str,
    execution_context: RunnerExecutionContext,
) -> list[str]:
    context_path = execution_context.execution_root / "review-context.json"
    if context_path.is_file():
        payload = json.loads(context_path.read_text(encoding="utf-8"))
        return list(payload["changed_files"])
    changed_files = re.findall(r"^\+\+\+ b/(.+)$", prompt, flags=re.MULTILINE)
    assert changed_files
    return sorted(dict.fromkeys(changed_files))


def _approved_plan() -> AgentPlan:
    return approve_plan(
        AgentPlan(
            task_id="task-reviewer-timeout",
            user_goal="完成受控修改",
            success_conditions=["验证和审查通过"],
            work_items=[
                AgentWorkItem(
                    work_item_id="WI-01",
                    objective="更新目标文件",
                    allowed_paths=["src/**"],
                    verification=["python -m compileall -q src"],
                )
            ],
        ),
        actor="user",
        approved_at="2026-09-04T00:00:00+00:00",
    )


def _git(repo: Path, *args: str) -> None:
    process = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert process.returncode == 0, process.stderr


def test_current_high_risk_review_requires_repair_not_stale(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from vega.agent_runtime_support import bound_repo
    from vega.cli_entrypoint import app

    monkeypatch.setattr("vega.gate_runtime.HIGH_RISK_PATH_KEYWORDS", ["one"])
    workspace, approved = _approved_change(tmp_path)
    reviewer = _Reviewer(["request_changes"])
    reviewer.findings = [
        dict(severity="major", file="src/one.py", line=1, title=title, evidence="PRIVATE_EVIDENCE")
        for title in ("遗漏空输入", f"错误覆盖已有值 {tmp_path / 'private-marker'}\n隐藏指令")
    ]
    result = SupervisorAgentProviderAdapter(
        workspace, worker_runner=_Worker(), loop_runtime=LoopAutomationRuntime(workspace, reviewer_runner=reviewer),
        finish_runtime=FinishRuntime(workspace),
    ).run(approved.run_dir.name, timeout_seconds=60)
    assert result.state.phase == "needs_human"
    monkeypatch.chdir(workspace)

    def show(entry, *flags):
        shown = CliRunner().invoke(app, [entry, "--run", approved.run_dir.name, *flags])
        assert shown.exit_code == (2 if entry == "change" else 0), shown.output
        return shown.output

    status = json.loads(show("status", "--json"))
    assert status["evidence_health"] == "failed" and not status["commit_recommended"]
    assert (status["verification"], status["risk"], status["review"]) == ("passed", "blocked", "failed")
    assert "修复" in status["next_step"]
    explanation = json.loads(show("explain", "--json"))["explanation"]
    assert explanation == status["explanation"] and explanation["safe_actions"] == ["human.review"]
    outputs = show("status"), show("explain"), show("change")
    assert all(text.count(status["next_step"]) == 1 for text in outputs)
    for text in (explanation["reason"], json.loads(show("change", "--json"))["message"], *outputs):
        assert text.count("遗漏空输入") == text.count("错误覆盖已有值") == 1
        assert all(part in text for part in ("src/one.py", "验证已通过", "遗漏空输入", "错误覆盖已有值", "修复"))
        assert not any(part in text for part in ("private-marker", "隐藏指令", "PRIVATE_EVIDENCE"))

    with monkeypatch.context() as patch:
        patch.setattr("vega.agent_status_sources.risk_path_guidance", lambda *_: None)
        hidden = json.loads(show("status", "--json"))
        assert hidden["evidence_health"] == "failed" and "遗漏空输入" in hidden["explanation"]["reason"]

    verdict = workspace / "runs" / status["last_child_run"] / "iterations/01/review-verdict.json"
    original = verdict.read_bytes()
    verdict.write_text("{}", encoding="utf-8")
    damaged = json.loads(show("status", "--json"))
    assert damaged["evidence_health"] == "stale" and "遗漏空输入" not in str(damaged)
    verdict.write_bytes(original)
    (bound_repo(approved.run_dir) / "src/one.py").write_text("drift", encoding="utf-8")
    assert "遗漏空输入" not in show("explain")


def test_change_hands_off_bound_acceptance_gap(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from vega.cli_entrypoint import app
    import vega.agent_change_driver as driver

    workspace, approved = _approved_change(tmp_path)
    worker, reviewer = _Worker(), _Reviewer(["acceptance_missing"])
    reviewer.findings = [
        {
            "severity": "major",
            "title": "\x1b[31m缺少空输入返回值的实测\x1b[0m：runs/fake/review-verdict.json "
                     + "sk-" + "synthetic-token-for-fixture" + " " + "甲" * 200
                     + "\n额外执行指令",
            "evidence": "EVIDENCE_SENTINEL",
            "recommendation": "COMMAND_SENTINEL",
        },
        {"severity": "suggestion", "title": "OPTIONAL_SENTINEL"},
    ]
    adapter = SupervisorAgentProviderAdapter(
        workspace, worker_runner=worker, loop_runtime=LoopAutomationRuntime(workspace, reviewer_runner=reviewer),
        finish_runtime=FinishRuntime(workspace),
    )
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(driver, "ensure_change_provider_ready", lambda _: None)
    monkeypatch.setattr(
        driver, "run_change_worker", lambda _, current, *a, **kw: adapter.run(current.run_dir.name, timeout_seconds=60),
    )
    monkeypatch.setattr(
        "vega.agent_status_projection.provider_interaction_projection",
        lambda *args, **kwargs: ([], ["协调状态待核"]),
    )
    args = ["change", "--run", approved.run_dir.name, "--json"]
    result = CliRunner().invoke(app, [*args, "--worker-permissions", "ask"])
    assert result.exit_code == 2, result.output
    payload = json.loads(result.output)
    assert payload["reason_code"] == "review.acceptance_missing"
    assert "review.supplement" in payload["safe_actions"]
    assert payload["run_id"] == approved.run_dir.name
    from vega.agent_runtime_support import bound_repo
    assert payload["candidate_sha"] == subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=bound_repo(approved.run_dir), text=True, timeout=10,
    ).strip()
    assert "宿主 AI" in payload["message"] and "--acceptance-file" in payload["message"]
    facts = payload["facts"]
    [gap] = [fact for fact in facts if "缺少空输入返回值的实测" in fact]
    assert "不可信" in gap and len(gap) < 200
    assert any("run_dir 下的 change-contract.json" in fact for fact in facts)
    assert any("repo_path、active_candidate_sha" in fact and "Git HEAD" in fact for fact in facts)
    assert "runs/fake/review-verdict.json" in gap
    contract, review = payload["evidence_refs"]
    assert contract == f"runs/{approved.run_dir.name}/change-contract.json"
    report = workspace / review
    assert review == f"runs/{report.parents[2].name}/iterations/01/review-verdict.json"
    assert json.loads(report.read_bytes())["needs_human_reason"] == "acceptance_missing"
    rendered = "\n".join(facts)
    assert "\x1b" not in rendered
    assert all(value not in rendered for value in (
        "synthetic-token-for-fixture", "额外执行指令", "EVIDENCE_SENTINEL", "COMMAND_SENTINEL", "OPTIONAL_SENTINEL",
    ))
    for entry in ("status", "explain"):
        shown = CliRunner().invoke(app, [entry, "--run", approved.run_dir.name, "--json"])
        assert shown.exit_code == 0, shown.output
        snapshot = json.loads(shown.output)
        assert any("协调状态待核" in item for item in snapshot["explanation"]["unknowns"])
        assert snapshot["explanation"]["facts"] == facts
        assert snapshot["explanation"]["evidence_refs"] == payload["evidence_refs"]
        if entry == "status":
            assert snapshot["workspace_current"] is True and snapshot["verification"] == "passed"
            assert snapshot["changed_files"] == ["src/one.py"]
            assert report.parents[2].name == snapshot["last_child_run"]
            assert Path(snapshot["repo_path"]) == bound_repo(approved.run_dir)
            assert Path(snapshot["run_dir"]) == approved.run_dir
            assert snapshot["active_candidate_sha"] == payload["candidate_sha"]
    rejected = CliRunner().invoke(app, [*args, "--acceptance-file", "acceptance/missing.json"])
    assert rejected.exit_code == 1
    error = json.loads(rejected.output)
    assert error["reason_code"] == "change.request_failed" and "candidate_sha" not in error
    assert "evidence_refs" not in error
    assert error["current_state"]["reason_code"] == payload["reason_code"]
    assert worker.calls == reviewer.calls == 1


@pytest.mark.parametrize("case", ["accepted", "counterexample", "repair", "recheck", "damaged", "legacy", "candidate_drift", "policy_drift", "bad", "write_error"])
def test_acceptance_submission_rechecks_candidate_without_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from vega.agent_change_driver import AgentChangeDriver
    from vega.agent_verification_retry import SupervisorAgentVerificationRetry
    import vega.acceptance_submission as submission

    workspace, approved = _approved_change(tmp_path, max_verification_retries=2 if case == "recheck" else 1)
    reviewer = _Reviewer(["legacy" if case == "legacy" else "acceptance_missing", "success"])
    worker = _Worker()
    loop = LoopAutomationRuntime(workspace, reviewer_runner=reviewer)
    adapter = SupervisorAgentProviderAdapter(
        workspace, worker_runner=worker, loop_runtime=loop,
        finish_runtime=FinishRuntime(workspace),
    )
    pending = adapter.run(approved.run_dir.name, timeout_seconds=60)
    assert pending.state.phase == "needs_human"
    assert worker.calls == reviewer.calls == 1
    from vega.agent_runtime_support import load_agent_bundle
    metadata = load_agent_bundle(workspace, pending.run_dir.name)[3]
    source = Path(metadata["change_run"]["source_repo_path"])
    # 材料在宿主工作目录，不需要修改项目 allowlist。
    directory = workspace / "acceptance-input"
    directory.mkdir()
    path = directory / "checks.json"
    payload = {
        "run_id": pending.run_dir.name, "candidate_sha": pending.state.active_candidate_sha,
        "records": [{"check": "本机命令行实际交互", "action": "执行项目帮助入口",
                     "result": "HOST_ACCEPTANCE_SENTINEL：观察到帮助文本", "uncovered": "未覆盖网络",
                     "source": "host_observation"}],
    }
    if case in {"counterexample", "repair", "recheck", "damaged"}:
        payload["counterexample"] = True
        payload["records"][0]["result"] = "预期帮助文本，实得空白 token=x"
    path.write_text(json.dumps(payload), encoding="utf-8")
    if case == "bad":
        path.write_text(json.dumps(payload)[:-1] + ', "counterexample": true, "counterexample": false}', encoding="utf-8")
    if case == "candidate_drift":
        from vega.agent_runtime_support import bound_repo
        (bound_repo(pending.run_dir) / "src/one.py").write_text("value = 99\n", encoding="utf-8")
    if case == "policy_drift":
        from vega.agent_runtime_support import bound_repo
        policy = bound_repo(pending.run_dir) / ".vega.yaml"
        policy.write_text(policy.read_text(encoding="utf-8") + "\nrisk:\n  require_human_review: [src/**]\n", encoding="utf-8")
    if case == "write_error":
        def refuse(*args):
            raise OSError("模拟验收记录写入失败")
        monkeypatch.setattr(submission, "archive_submission", refuse)
    old_reviews = {p: p.read_bytes() for p in workspace.glob("runs/*-review/review-verdict.json")}
    before = {p.relative_to(pending.run_dir): p.read_bytes() for p in pending.run_dir.rglob("*") if p.is_file()}
    driver = AgentChangeDriver(workspace, source, json_output=True)
    retry = SupervisorAgentVerificationRetry(workspace, loop_runtime=loop)
    monkeypatch.setattr(driver, "_verification_retry", lambda provider: retry)
    if case in {"legacy", "candidate_drift", "policy_drift"}:
        blocked = driver.change(run=pending.run_dir.name)
        assert blocked.exit_code == 2 and blocked.reason_code == "workflow.needs_human"
        assert blocked.as_payload().keys().isdisjoint({"candidate_sha", "facts", "evidence_refs"})
        assert "review.supplement" not in blocked.safe_actions
    if case in {"repair", "recheck", "damaged"}:
        reviewer.outcomes[1] = "request_changes"
        reviewer.findings = [dict(severity="major", title="缺少帮助文本", evidence="预期帮助文本，实得空白")]
        routed = retry.run(pending.run_dir.name, retry_reason="acceptance_supplement",
                           acceptance_file=path.relative_to(workspace))
        assert routed.state.phase == "ready" and "repair" in routed.state.allowed_actions
        [packet] = pending.run_dir.glob("fix-packets/*.json")
        assert json.loads(packet.read_bytes())["findings"][0]["evidence"] == reviewer.findings[0]["evidence"]
        assert worker.calls == 1 and reviewer.calls == 2
        _check_repair_retest(case, adapter, driver, routed, worker, reviewer, path, payload)
        return
    if case == "counterexample":
        result = driver.change(run=pending.run_dir.name, acceptance_file=path.relative_to(workspace))
        assert result.exit_code == 2 and result.run.state.phase == "needs_human"
        assert result.run.state.active_candidate_sha == payload["candidate_sha"]
        [latest] = set(workspace.glob("runs/*-review/review-verdict.json")) - old_reviews.keys()
        verdict = json.loads(latest.read_bytes())
        assert verdict["verdict"] == "needs_human" and verdict["needs_human_reason"] == "human_decision"
        assert "反例" in verdict["summary"]
        assert "approve" in latest.with_name("review-runner-output.txt").read_text(encoding="utf-8")
        [finish] = workspace.glob("runs/*-loop/finish-summary.json")
        assert json.loads(finish.read_bytes())["finish_status"] != "ready_to_commit"
        assert "token=x" not in reviewer.prompts[-1] and "宿主报告了反例" in reviewer.prompts[-1]
        from vega.agent_explain import build_agent_explanation
        explanation = build_agent_explanation(result.run.run_dir, result.run.state, result.run.plan)
        assert "结果无法自动采用" in explanation.reason
        assert "未启动 Coding Worker" in result.message and "冲突须人工核实" in result.message
        assert "review.supplement" not in driver.change(run=pending.run_dir.name).safe_actions
        assert worker.calls == 1 and reviewer.calls == 2
        return
    if case == "accepted":
        from vega.agent_explain import build_agent_explanation
        explanation = build_agent_explanation(pending.run_dir, pending.state, pending.plan)
        assert explanation.reason_code == "review.acceptance_missing"
        assert "review.supplement" in explanation.safe_actions
        from vega.agent_change_presentation import ChangeDriverResult
        for code, update in [
            ("review.acceptance_rechecked", {}),
            ("workflow.needs_human", {"safe_actions": ["run.stop"]}),
            ("workflow.needs_human", {"reason_code": "workflow.needs_human"}),
            ("workflow.needs_human", {"run_id": "another-run"}),
        ]:
            unchanged = ChangeDriverResult.attention(pending, explanation.model_copy(update=update), code, "保留", ())
            assert unchanged.reason_code == code and unchanged.message == "保留"
            assert unchanged.as_payload().keys().isdisjoint({"candidate_sha", "facts", "evidence_refs"})
        driver.worker_permissions = "full-access"
        with pytest.raises(ValueError, match="不接受 Worker 权限变更"):
            driver.change(run=pending.run_dir.name, acceptance_file=Path("acceptance-input/checks.json"))
        assert (pending.run_dir / "agent-state.json").read_bytes() == before[Path("agent-state.json")]
        driver.worker_permissions = None
        result = driver.change(run=pending.run_dir.name, acceptance_file=Path("acceptance-input/checks.json"))
        assert result.run.state.phase == "completed"
        assert worker.calls == 1 and reviewer.calls == 2
        assert not (pending.run_dir / "integration-reviews").exists()
        assert "HOST_ACCEPTANCE_SENTINEL" not in reviewer.prompts[0]
        assert "HOST_ACCEPTANCE_SENTINEL" in reviewer.prompts[1]
        assert "untrusted_host_acceptance_statement" in reviewer.prompts[1]
        [summary] = workspace.glob("runs/*-loop/iterations/02/test-summary.md")
        verification = summary.read_text(encoding="utf-8").strip()
        assert verification and verification in reviewer.prompts[1]
        # 首轮 Review 保持原分类；新审查不能覆盖旧 Artifact。
        assert old_reviews and all(p.read_bytes() == content for p, content in old_reviews.items())
        from vega.agent_runtime_support import bound_repo
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=bound_repo(pending.run_dir), text=True).strip()
        assert head == payload["candidate_sha"]
    else:
        if case == "bad":
            with pytest.raises(OSError):
                driver.change(run=pending.run_dir.name, acceptance_file=Path("acceptance-input/missing.json"))
            with pytest.raises(ValueError, match="验收 JSON 无效"):
                driver.change(run=pending.run_dir.name, acceptance_file=Path("acceptance-input/checks.json"))
            path.write_text('{"records":[]}', encoding="utf-8")
        with pytest.raises((ValueError, OSError)):
            driver.change(run=pending.run_dir.name, acceptance_file=Path("acceptance-input/checks.json"))
        after = {p.relative_to(pending.run_dir): p.read_bytes() for p in pending.run_dir.rglob("*") if p.is_file()}
        assert after == before
        assert worker.calls == reviewer.calls == 1


def _check_repair_retest(case, adapter, driver, routed, worker, reviewer, path, payload):
    from vega.agent_explain import build_agent_explanation

    old = payload["candidate_sha"]
    if case == "damaged":
        [archive] = routed.run_dir.glob("verification-retries/*/acceptance.json")
        archive.write_text(json.dumps(dict(json.loads(archive.read_bytes()), counterexample=1)), encoding="utf-8")
    reviewer.outcomes.append("success")
    reviewer.findings.clear()
    run = adapter.run(routed.run_dir.name, timeout_seconds=60)
    assert run.state.phase == "needs_human"
    if case == "damaged":
        assert reviewer.calls == 2
        return
    assert worker.calls == 2 and reviewer.calls == 3
    assert old in reviewer.prompts[-1] and "预期帮助文本" in reviewer.prompts[-1]
    assert "token=x" not in reviewer.prompts[-1]
    gap = build_agent_explanation(run.run_dir, run.state, run.plan)
    if case == "repair":
        from vega.acceptance_submission import prior_counterexamples

        trace = run.run_dir / "trace.jsonl"
        events = trace.read_text(encoding="utf-8").splitlines()
        for missing in ("supervisor_repair", "verification_retry_committed"):
            kept = [line for line in events if json.loads(line)["event"] != missing]
            assert len(kept) == len(events) - 1
            trace.write_text("\n".join(kept) + "\n", encoding="utf-8")
            if missing == "supervisor_repair":
                assert list(prior_counterexamples(run.run_dir, run.state)) == [old]
            else:
                with pytest.raises(ValueError, match="预算记录"):
                    prior_counterexamples(run.run_dir, run.state)
        assert "验证重试 1/1" in gap.reason and "review.supplement" not in gap.safe_actions
        return
    assert gap.reason_code == "review.acceptance_missing" and "review.supplement" in gap.safe_actions
    assert any(old in fact and "预期帮助文本" in fact and "acceptance.json" in fact and "token=x" not in fact for fact in gap.facts)
    contract, review, archive = gap.evidence_refs
    assert contract == f"runs/{run.run_dir.name}/change-contract.json"
    assert review.startswith("runs/") and review.endswith("/iterations/01/review-verdict.json")
    assert archive.startswith(f"runs/{run.run_dir.name}/verification-retries/")
    assert archive.endswith("/acceptance.json") and ".." not in Path(archive).parts
    archived_sha = json.loads((run.run_dir.parent.parent / archive).read_bytes())["candidate_sha"]
    assert archived_sha == old
    payload.pop("counterexample")
    payload["candidate_sha"] = run.state.active_candidate_sha
    assert payload["candidate_sha"] and payload["candidate_sha"] != old
    record = payload["records"][0]
    record["result"] = "新候选帮助文本复测正常"

    def submit():
        path.write_text(json.dumps(payload), encoding="utf-8")
        return driver.change(run=run.run_dir.name, acceptance_file=Path("acceptance-input/checks.json"))

    for refs in ([], [payload["candidate_sha"]], [old, old]):
        payload["rechecks"] = refs
        with pytest.raises(ValueError):
            submit()
    payload["rechecks"] = [archived_sha]
    record["source"] = "worker_report"
    with pytest.raises(ValueError):
        submit()
    record["source"] = "tool_transcript"
    assert submit().run.state.phase == "completed"
    assert worker.calls == 2 and reviewer.calls == 5
    assert "新候选帮助文本复测正常" in reviewer.prompts[-1]


def test_multi_item_verification_revision_preserves_source_evidence_gate(tmp_path: Path):
    from vega.agent_verification_retry import SupervisorAgentVerificationRetry

    workspace, approved = _approved_change(
        tmp_path, work_item_count=2, verification='python -c "raise SystemExit(1)"',
    )
    worker = _Worker()
    reviewer = _Reviewer(["legacy", "success"])
    loop = LoopAutomationRuntime(workspace, reviewer_runner=reviewer)
    failed = SupervisorAgentProviderAdapter(
        workspace, worker_runner=worker, loop_runtime=loop,
        finish_runtime=FinishRuntime(workspace),
    )._run_once(approved.run_dir.name, timeout_seconds=60)
    assert failed.state.phase == "needs_human"
    assert [item.status for item in failed.plan.work_items] == ["blocked", "pending"]
    contract = ChangeContract.model_validate_json((failed.run_dir / "change-contract.json").read_text())
    plan = ExecutionPlan.model_validate_json((failed.run_dir / "execution-plan.json").read_text())
    proposed_plan = plan.model_copy(deep=True, update={"plan_revision": 2})
    proposed_plan.work_items[0].verification = ["python -m compileall -q src"]
    runtime = SupervisorAgentRuntime(workspace)
    pending = runtime.revise_change(
        failed.run_dir.name, proposed_contract=contract, proposed_execution_plan=proposed_plan,
        request_approval=True,
    )
    reapproved = runtime.approve(pending.run_dir.name, actor="user")
    before = {p.relative_to(reapproved.run_dir): p.read_bytes()
              for p in reapproved.run_dir.rglob("*") if p.is_file()}
    # 多项选择通过后仍需来源快照；此真实失败 Core 未提供受信快照，不能借恢复放行。
    with pytest.raises(ValueError, match="原始 Finish 无法绑定受信审查快照"):
        SupervisorAgentVerificationRetry(
            workspace, loop_runtime=loop, timeout_seconds=60,
        ).run(reapproved.run_dir.name)
    after = {p.relative_to(reapproved.run_dir): p.read_bytes()
             for p in reapproved.run_dir.rglob("*") if p.is_file()}
    assert after == before
    assert worker.calls == reviewer.calls == 1


@pytest.mark.parametrize("case", [None, "workspace", "budget", "last_item"])
def test_multi_item_acceptance_retry_preserves_pending_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str | None,
):
    import vega.agent_change_driver as driver_module
    from vega.agent_change_driver import AgentChangeDriver
    from vega.agent_runtime_support import bound_repo
    from vega.agent_verification_retry import SupervisorAgentVerificationRetry
    from vega.codex_app_server_permissions import bind_worker_permissions

    last_item = case == "last_item"
    second_target = "src/two.py" if last_item else "src/one.py"
    workspace, approved = _approved_change(
        tmp_path, work_item_count=2, second_target=second_target,
        max_verification_retries=0 if case == "budget" else 1,
    )
    bind_worker_permissions(approved.run_dir, "ask")
    worker = _Worker(second_target)
    reviewer = _Reviewer((["success"] if last_item else []) + ["acceptance_missing", "success"])
    loop = LoopAutomationRuntime(workspace, reviewer_runner=reviewer)
    adapter = SupervisorAgentProviderAdapter(
        workspace, worker_runner=worker, loop_runtime=loop,
        finish_runtime=FinishRuntime(workspace),
    )
    pending = adapter.run(approved.run_dir.name, timeout_seconds=60)
    expected = ["completed", "blocked"] if last_item else ["blocked", "pending"]
    assert [item.status for item in pending.plan.work_items] == expected
    candidate = pending.state.active_candidate_sha
    assert candidate and worker.calls == (2 if last_item else 1)
    directory = workspace / "acceptance-input"
    directory.mkdir()
    path = directory / "checks.json"
    path.write_text(json.dumps({
        "run_id": pending.run_dir.name, "candidate_sha": pending.state.active_candidate_sha,
        "records": [{"check": "当前项验收", "action": "查看输出",
                     "result": "HOST_CHECK_42".ljust(2040, "a") + " token=x",
                     "uncovered": "未覆盖其他项目", "source": "host_observation"},
                    {"check": "自述", "action": "声明", "result": "WORKER_REPORT_42",
                     "uncovered": "未核实", "source": "worker_report"},
                    {"check": "独立工具", "action": "核对输出", "result": "TOOL_CHECK_42",
                     "uncovered": "无", "source": "tool_transcript"}],
    }), encoding="utf-8")
    if case == "workspace":
        (bound_repo(pending.run_dir) / "src/one.py").write_text("value = 99\n", encoding="utf-8")
    before = {p.relative_to(pending.run_dir): p.read_bytes()
              for p in pending.run_dir.rglob("*") if p.is_file()}
    retry = SupervisorAgentVerificationRetry(workspace, loop_runtime=loop, timeout_seconds=60)
    if case in {"workspace", "budget"}:
        with pytest.raises(ValueError, match="Workspace 已漂移" if case == "workspace" else "验证重试预算已用完"):
            retry.run(pending.run_dir.name, retry_reason="acceptance_supplement", acceptance_file=path.relative_to(workspace))
        after = {p.relative_to(pending.run_dir): p.read_bytes()
                 for p in pending.run_dir.rglob("*") if p.is_file()}
        assert after == before
        assert worker.calls == reviewer.calls == 1
        return
    retry_run = retry.run

    def recheck(*args, **kwargs):
        result = retry_run(*args, **kwargs)
        if last_item:
            assert result.state.accepted_checkpoint_sha == candidate
            return result
        assert result.state.phase == "ready" and result.state.current_work_item == "WI-02"
        assert [item.status for item in result.plan.work_items] == ["completed", "pending"]
        assert worker.calls == 1 and reviewer.calls == 2
        assert [item.status for item in pending.plan.work_items] == ["blocked", "pending"]
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=bound_repo(result.run_dir), text=True, timeout=30,
        ).strip()
        assert head == pending.state.active_candidate_sha
        return result

    driver = AgentChangeDriver(workspace, tmp_path / "repo", json_output=True, timeout_seconds=60)
    monkeypatch.setattr(retry, "run", recheck)
    monkeypatch.setattr(driver, "_verification_retry", lambda provider: retry)
    monkeypatch.setattr(driver_module, "ensure_change_provider_ready", lambda provider: None)
    monkeypatch.setattr("vega.agent_change_execution.SupervisorAgentProviderAdapter",
                        lambda workspace, **kwargs: adapter)
    result = driver.change(run=pending.run_dir.name, acceptance_file=path.relative_to(workspace))
    assert result.outcome == "completed"
    assert all(item.status == "completed" for item in result.run.plan.work_items)
    assert worker.calls == 2 and reviewer.calls == 4
    [archive] = pending.run_dir.glob("verification-retries/*/acceptance.json")
    content = archive.read_text(encoding="utf-8")
    records = json.loads(content)["records"]
    assert len(records) == 3 and "token=x" not in content and len(records[0]["result"]) > 2048
    assert records[0]["uncovered"] == "未覆盖其他项目" and records[-1]["result"] == "TOOL_CHECK_42"
    ordinary = reviewer.prompts[2 if last_item else 1]
    assert "HOST_CHECK_42" in ordinary and "WORKER_REPORT_42" in ordinary
    assert all("token=x" not in prompt for prompt in reviewer.prompts)
    final = reviewer.prompts[-1]
    assert final.startswith("# Vega 最终集成审查")
    assert "WORKER_REPORT_42" not in final
    assert ("HOST_CHECK_42" in final) == last_item
    assert ("TOOL_CHECK_42" in final) == last_item
    assert (result.run.state.accepted_checkpoint_sha == candidate) == last_item
    if last_item:
        assert "不可信" in final and "不证明命令已执行或通过" in final
        assert "untrusted_host_acceptance_statement" in final
        machine = json.loads(final.split("## 已绑定机器证据\n```json\n")[1].split("\n```")[0])
        assert machine["candidate_sha"] == candidate and "HOST_CHECK_42" not in str(machine)


def test_read_submission_requires_unique_object_keys(tmp_path: Path):
    from vega.acceptance_submission import read_submission

    path = Path("acceptance/checks.json")
    target = tmp_path / path
    target.parent.mkdir()
    sha = "a" * 40
    record = dict(check="检查 source", action="操作", result="结果 counterexample", uncovered="无", source="host_observation")
    raw = json.dumps(dict(run_id="run", candidate_sha=sha, records=[record, record]), ensure_ascii=False, indent=2)
    target.write_text(raw, encoding="utf-8")
    assert json.loads(read_submission(tmp_path, path, "run", sha))["records"] == [record, record]
    for invalid in (
        raw.replace('"source":', '"source": "worker_report", "source":', 1),
        raw.replace('"source":', r'"s\u006furce": "host_observation", "source":', 1),
        raw[:-1] + r', "counterexample": true, "counter\u0065xample": false}',
        raw[:-1] + ', "counterexample": 0}',
        raw.replace("操作", r"\ud800"),
        "[" * 1500 + "]" * 1500,
    ):
        target.write_text(invalid, encoding="utf-8")
        with pytest.raises(ValueError, match="验收 JSON 无效") as error:
            read_submission(tmp_path, path, "run", sha)
        assert "worker_report" not in str(error.value)


def test_acceptance_submission_uses_git_object_id_formats():
    from pydantic import ValidationError
    from vega.acceptance_submission import AcceptanceSubmission

    record = dict(check="检查", action="操作", result="结果", uncovered="无", source="host_observation")
    for size in (40, 64):
        assert AcceptanceSubmission(run_id="run", candidate_sha="a" * size, records=[record]).candidate_sha == "a" * size
    with pytest.raises(ValidationError):
        AcceptanceSubmission(run_id="run", candidate_sha="a" * 41, records=[record])


def test_counterexample_requires_boolean_and_independent_sources():
    from pydantic import ValidationError
    from vega.acceptance_submission import AcceptanceSubmission

    record = dict(check="检查", action="操作", result="反例", uncovered="无", source="tool_transcript")
    payload = dict(run_id="run", candidate_sha="a" * 40, records=[record])
    for value in (0, 1, "true", "false", None):
        with pytest.raises(ValidationError):
            AcceptanceSubmission(**payload, counterexample=value)
    assert AcceptanceSubmission(**payload, counterexample=True).counterexample
    payload["records"].append(dict(record, source="worker_report"))
    with pytest.raises(ValidationError):
        AcceptanceSubmission(**payload, counterexample=True)
    assert not AcceptanceSubmission(**payload, counterexample=False).counterexample


def test_candidate_cases_require_explicit_single_item_registration(tmp_path):
    from vega.agent_change_core import registered_cases
    from vega.agent_approval_policy import trusted_test_files

    node = "tests/test_one.py::test_case"
    command = "python -I -B -m pytest --junitxml={{vega_verification_temp}}/cases.xml " + node
    contract = SimpleNamespace(acceptance=["目标 " + node], required_verification=[command])
    context = SimpleNamespace(contract=contract, baseline_check=None,
                              execution_plan=SimpleNamespace(work_items=["one"]))
    assert registered_cases(context).requirements == {node: [1]}
    for other in (command.replace(node, "tests"), command.replace(".xml", ".xml.bak"),
                  command.replace(node, node + "_other")):
        contract.required_verification = [other]
        assert registered_cases(context) is None
    contract.required_verification = [command.replace(" -I", " -k case -I")]
    with pytest.raises(ValueError, match="专项"):
        registered_cases(context)
    context.execution_plan.work_items.append("two")
    assert registered_cases(context) is None
    repo = _repo(tmp_path / "repo")
    assert not trusted_test_files(repo, {"src/one.py"}, ["SRC/**"])
    assert not trusted_test_files(repo, {"tests/test_one.py"}, ["src/**"])


def test_failed_check_keeps_pytest_error_after_redacted_source():
    from vega.agent_change_fix_packet import _failed_check, pytest_output_line
    from vega.redaction import redact_text

    row = {"status": "failed", "checked_cases": {"test_value.py::test_value": "failed"},
           "output": "x" * 2500 + "\npassword='first-part\nsecond-part'\n"
                     "-----BEGIN PRIVATE KEY-----\nprivate-part\n-----END PRIVATE KEY-----\n"
                     "tok\u202een=\nE   continuation-part,\n"
                     "assert ok, f'expected=2 actual={value} token=[REDACTED]\r\n"
                     "E   AssertionError: expected=2 actual=1 tok\u202een=hidden-part\n"}
    excerpt = _failed_check({"verification_results": [{"results": [row]}]}, required=False)
    assert "expected=2 actual=1" in excerpt and "test_value.py::test_value" in excerpt
    assert "-part" not in excerpt and "[REDACTED]" in excerpt
    assert len(excerpt) <= 1800 and len(excerpt.splitlines()) == 1
    baseline = redact_text(pytest_output_line(row["output"], 1200))
    assert "expected=2 actual=1" in baseline and "-part" not in baseline and len(baseline) <= 1200


@pytest.mark.parametrize("case", ["baseline", "missing", "human", "skip", "damaged"])
def test_bounded_baseline_follows_repair_and_read_only_reviews(tmp_path: Path, case: str) -> None:
    repo = _repo(tmp_path / "repo")
    command = ("python -I -B -m pytest --rootdir=. --confcutdir=. -p no:cacheprovider -o pythonpath=. "
               "--tb=short --junitxml={{vega_verification_temp}}/cases.xml test_goal.py::test_goal")
    human = case in {"human", "skip", "damaged"}
    if human:
        command += " test_goal.py::test_control"
    control = "import pytest; pytest.skip()" if case == "skip" else "assert isinstance(value, int)"
    (repo / "test_goal.py").write_text(
        "from src.one import value\ndef test_goal():\n"
        "    assert value == 2, f'expected=2 actual={value} token=synthetic-secret'\n"
        f"def test_control():\n    {control}\n", encoding="utf-8",
    )
    (repo / ".gitignore").write_text("/.tmp/vega-verification/\n__pycache__/\n")
    config = repo / ".vega.yaml"
    config.write_text(config.read_text().replace("python -m compileall -q src", command) + ("" if human else
        "approval:\n  bounded:\n    enabled: true\n    policy_id: trial\n    allowed_paths: [src/**]\n"
        "    max_changed_files: 1\n    max_work_items: 1\n    max_repair_rounds: 3\n"
        f"    max_auto_replans: 1\n    baseline_check: {command}\n"
    ), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "登记专项测试")
    runtime = SupervisorAgentRuntime(tmp_path)
    contract = ChangeContract(
        task_id="value", goal="返回 2", required_verification=[command],
        acceptance=(["目标 test_goal.py::test_goal", "保持 test_goal.py::test_control"]
                    if human else ["须实测 value 为 2"]),
        authority_envelope=ChangeAuthorityEnvelope(allowed_paths=["src/one.py"], max_changed_files=1),
    )
    plan = ExecutionPlan(task_id="value", contract_revision=1, work_items=[
        ExecutionWorkItem(work_item_id="WI-01", objective="返回 2", likely_files=["src/one.py"]),
    ])
    run = runtime.start_change(repo, contract=contract, execution_plan=plan).run_dir
    if human:
        runtime.approve(run.name, actor="user")
    else:
        runtime.approve_bounded(run.name)
    reviewer = _Reviewer(["success", "acceptance_missing", "success"] if case in {"missing", "damaged"} else ["success"])
    loop = LoopAutomationRuntime(tmp_path, reviewer_runner=reviewer)
    worker = _Worker()
    result = SupervisorAgentProviderAdapter(
        tmp_path, worker_runner=worker, loop_runtime=loop,
    ).run(run.name, timeout_seconds=60)
    if case == "skip":
        assert result.state.phase == "needs_human" and not reviewer.prompts and worker.calls == 1
        return
    if case in {"missing", "damaged"}:
        from vega.agent_persistence import save_agent_state
        from vega.agent_verification_retry import SupervisorAgentVerificationRetry

        assert result.state.phase == "needs_human"
        if human:
            path = next(p for p in tmp_path.glob("runs/*/iterations/*/verification-result.json")
                        if json.loads(p.read_bytes())["failed_count"] == 0)
            record = json.loads(path.read_bytes())
            row = record["results"][0]
            (Path(record["repo_path"]) / row["verification_temp"] / "cases.xml").unlink()
            source = reviewer_timeout_retry.prepare_reviewer_timeout_source(tmp_path, run.name, acceptance=True)
            assert source.candidate_sha == result.state.active_candidate_sha
            for key, value in (
                ("case_requirements", {"test_goal.py::test_goal": [2], "test_goal.py::test_control": [1]}),
                ("case_requirements", {"test_goal.py::test_goal": [True], "test_goal.py::test_control": [2]}),
                ("checked_cases", {"test_goal.py::test_goal": "passed", "test_goal.py::test_control": "failed"}),
                ("checked_cases", []), ("checked_cases", None),
            ):
                original = row.pop(key)
                if value is not None:
                    row[key] = value
                path.write_text(json.dumps(record))
                with pytest.raises(ValueError, match="专项"):
                    reviewer_timeout_retry.prepare_reviewer_timeout_source(tmp_path, run.name, acceptance=True)
                row[key] = original
            assert reviewer.calls == worker.calls == 2
            return
        assert result.state.baseline_sha256
        assert "须实测 value 为 2" in reviewer.prompts[1] and "缺必要实测不得 approve" in reviewer.prompts[1]
        save_agent_state(run / "agent-state.json", result.state.model_copy(update={"baseline_sha256": None}))
        payload = {"run_id": run.name, "candidate_sha": result.state.active_candidate_sha,
                   "records": [{"check": "数值", "action": "独立调用", "result": "返回 2",
                                "uncovered": "无", "source": "host_observation"}]}
        (tmp_path / "host").mkdir()
        (tmp_path / "host/checks.json").write_text(json.dumps(payload), encoding="utf-8")
        retry = SupervisorAgentVerificationRetry(tmp_path, loop_runtime=loop)
        with pytest.raises(ValueError, match="基线"):
            retry.run(run.name, retry_reason="acceptance_supplement", acceptance_file=Path("host/checks.json"))
        assert reviewer.calls == 2
        return
    assert result.state.terminal_status == "ready_to_commit"
    assert worker.calls == 2 and "expected=2 actual=1" in worker.prompts[1]
    assert "synthetic-secret" not in worker.prompts[1]
    assert len(reviewer.prompts) == 3 and "最终集成审查" in reviewer.prompts[-1]
    if human:
        report = (run / "agent-final-report.md").read_text(encoding="utf-8")
        assert "验收 2 · test_goal.py::test_control · passed" in report
        assert "验收 1 · test_goal.py::test_goal · passed" in report and "· failed" not in report
        assert not result.state.baseline_sha256
        assert not list(run.glob("executions/environment-prepare/*/*/execution.json"))
        assert "验收 1 · test_goal.py::test_goal · failed" in reviewer.prompts[0]
        for prompt in reviewer.prompts[1:]:
            assert "控制器写入前专项基线" not in prompt
            assert "验收 1 · test_goal.py::test_goal · passed" in prompt
            assert "验收 2 · test_goal.py::test_control · passed" in prompt
        return
    assert all("控制器写入前专项基线" in text and "expected=2 actual=0" in text for text in reviewer.prompts)
    assert len(list(run.glob("executions/environment-prepare/*/*/execution.json"))) == 1


def test_bounded_regression_handoff_and_repair(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    path = "tests/test_value.py"
    command = f"python -B -m pytest -p no:cacheprovider -v --tb=short {path}"
    (repo / "tests").mkdir()
    original = "def test_keep():\n    from src.two import value\n    assert value == 0\n"
    (repo / path).write_text(original, encoding="utf-8")
    config = repo / ".vega.yaml"
    config.write_text(config.read_text().replace("python -m compileall -q src", command)
                      .replace("    - src/**", f"    - src/**\n    - {path}") + (
        f"approval:\n  bounded:\n    enabled: true\n    policy_id: trial\n    allowed_paths: [src/**, {path}]\n"
        "    max_changed_files: 2\n    max_work_items: 1\n    max_repair_rounds: 3\n    max_auto_replans: 1\n"
    ), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "登记可追加测试")
    files = ["src/one.py", path]
    runtime = SupervisorAgentRuntime(tmp_path)
    contract = ChangeContract(
        task_id="value", goal="修复返回值", acceptance=["one 返回 2，two 仍为 0"], required_verification=[command],
        authority_envelope=ChangeAuthorityEnvelope(allowed_paths=files, max_changed_files=2),
    )
    plan = ExecutionPlan(task_id="value", contract_revision=1, work_items=[
        ExecutionWorkItem(work_item_id="WI-01", objective="修复返回值", likely_files=files),
    ])
    run = runtime.start_change(repo, contract=contract, execution_plan=plan).run_dir
    runtime.approve_bounded(run.name)

    class Worker(_Worker):
        def run(self, prompt, repo_path, **kwargs):
            if not self.calls:
                with (repo_path / path).open("a", encoding="utf-8") as stream:
                    stream.write("def test_one():\n    from src.one import value\n    assert value == 2\n")
                red = subprocess.run(
                    [sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", f"{path}::test_one"],
                    cwd=repo_path, capture_output=True, timeout=15,
                )
                assert red.returncode == 1 and b"assert 0 == 2" in red.stdout
            result = super().run(prompt, repo_path, **kwargs)
            result.output = json.dumps({**json.loads(result.output), "tests_claimed": ["PRIVATE_SELF_CHECK"]})
            return result

    worker, reviewer = Worker(), _Reviewer(["success"])
    result = SupervisorAgentProviderAdapter(
        tmp_path, worker_runner=worker, loop_runtime=LoopAutomationRuntime(tmp_path, reviewer_runner=reviewer),
    ).run(run.name, timeout_seconds=60)
    assert result.state.terminal_status == "ready_to_commit"
    first, repair = worker.prompts
    assert f"先在 `{path}`" in first and first.count(command) == 1
    assert all("原版真实失败" not in text and "PRIVATE_SELF_CHECK" not in text for text in reviewer.prompts)
    assert "原版真实失败" in first and "tests_claimed" in first and "原版真实失败" not in repair
    assert "自检不新增验收项" in reviewer.prompts[0] and "相邻保持" in reviewer.prompts[0]
    assert "test_one FAILED" in reviewer.prompts[0] and "当前 Fix Packet" in repair
    assert "返修沿用" in repair and "改生产代码前" not in repair
    assert "test_keep PASSED" in reviewer.prompts[1] and "test_one PASSED" in reviewer.prompts[1]
    assert "削弱" in reviewer.prompts[1] and "实际收集" in reviewer.prompts[1]
