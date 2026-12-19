from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from vega.agent_change_presentation import ChangeDriverResult
from vega.agent_contract import (
    AgentObservation,
    AgentPlan,
    AgentState,
    AgentStatusCard,
    AgentWorkItem,
    canonical_digest,
)
from vega.agent_status_evidence import build_supervisor_evidence
from vega.agent_status_card import _build_status_card
from vega.agent_explain import build_agent_explanation
from vega.agent_visibility import render_agent_status_card
from vega.execution_control import ExecutionLease
from vega.project_config import ScopeConfig, scope_policy_sha256
from vega.scope_gate import ScopeGateResult


def test_status_card_renders_plan_risk_notes_without_changing_risk_gate() -> None:
    card = AgentStatusCard(
        run_id="run-01",
        task_id="task-01",
        phase="ready",
        task_goal="修复问题",
        work_item_label="W1 / 1",
        worker_label="未启动",
        risk="not_run",
        next_step="等待执行",
        plan_risk_notes=["涉及并发状态，需要人工关注"],
    )

    rendered = render_agent_status_card(card)

    assert "## 计划风险提示" in rendered
    assert "涉及并发状态，需要人工关注" in rendered
    assert "不改变 Risk Gate 结果" in rendered
    assert "当前执行计划中的风险提示" in rendered
    assert "不能代替风险审查" in rendered
    assert "批准 Plan" not in rendered
    assert "- Risk：尚未运行" in rendered

    without_notes = render_agent_status_card(card.model_copy(update={"plan_risk_notes": []}))
    assert "## 计划风险提示" not in without_notes


def test_supervisor_evidence_requires_bound_success_artifacts(tmp_path: Path) -> None:
    run_dir = _run_dir(tmp_path)
    state = _state()
    observation = _observation()
    observation = _write_valid_evidence(run_dir, observation, state)

    evidence = build_supervisor_evidence(run_dir, state, observation, _plan())

    assert [item.label for item in evidence] == [
        "Worker 执行",
        "计划范围（Worker 后）",
        "计划范围（Core 后）",
        "核心完成",
    ]
    assert [item.status for item in evidence] == [
        "passed",
        "passed",
        "passed",
        "passed",
    ]


@pytest.mark.parametrize("case", [
    "current", "security", "limit", "old", "duplicate", "foreign", "control", "sensitive",
    "stale", "tamper", "bool_round", "bool_count", "empty", "required", "mixed", "foreign_required",
])
def test_risk_guidance_requires_bound_current_paths(tmp_path: Path, case: str) -> None:
    run_dir = _run_dir(tmp_path)
    state = _state().model_copy(update={"phase": "needs_human", "execution_protocol": 2})
    path = {"current": "src/example.py", "sensitive": "key.pem"}.get(case, "tests/security/test_example.py")
    files = [path, *(f"src/{i}.py" for i in range(7 if case == "limit" else 1))]
    plan = _plan(files)
    observation = _observation().model_copy(update={"changed_files": files})
    observation = _write_valid_evidence(run_dir, observation, state).model_copy(update={
        "risk": "blocked", "verification": "passed", "core_evidence": "passed",
    })
    hit = {"foreign": "other.py", "control": "bad\u202ename", "limit": ", ".join(files)}.get(case, path)
    reason = dict(code="high_risk_paths", severity="high", message="不可信原文", evidence=hit)
    gate = dict(risk="high", recommendation="human-review", reasons=[reason] * (2 if case == "duplicate" else 1),
                changed_files=files[::-1])
    if case in {"required", "mixed", "foreign_required"}:
        if case != "mixed":
            gate["reasons"] = []
        gate["required_reviews"] = [dict(id="policy", label="权限", matched_files=[
            "other.py" if case == "foreign_required" else path,
        ])]
    source = "" if case == "empty" else "reflect"
    iteration = dict(iteration=True if case == "bool_round" else 1, verification_status="passed",
                     reflect_run=source, risk_gate_source_run=source, risk_gate_status="success",
                     risk_gate_risk="high", risk_gate_recommendation="human-review")
    rounds = [iteration, dict(iteration, iteration=2)] if case == "old" else [iteration]
    finish = dict(run_id=observation.child_run, finish_status="needs_human", verification_passed=True,
                  latest_verification_failed=False, iterations=rounds, risk_gate_results=[gate],
                  artifact_integrity=dict(valid=True, risk_gate_result_count=True if case == "bool_count" else 1, issues=[]),
                  evidence_freshness=dict(fresh=True, source_run=source, issues=[]))
    observation = _bind_human_finish(run_dir, observation, finish)
    if case == "tamper":
        (run_dir.parent / observation.child_run / "finish-summary.json").write_text("{}")
    items = build_supervisor_evidence(run_dir, state, observation, plan)
    status = dict(recorded_phase=state.phase, effective_phase=state.phase, allowed_actions=["human"],
                  risk="blocked", verification="passed", workspace_current=case != "stale",
                  evidence_health="passed" if items[-1].status == "passed" else "stale")
    decision = SimpleNamespace(reason_code="gate.risk.blocked", reason="原告警", source="deterministic",
                               selected_action="human", allowed_actions=["human"])
    card = SimpleNamespace(phase=state.phase, integrity_warning=None, supervisor_evidence=items, **status)
    projection = SimpleNamespace(state=state, plan=plan, payload=status, observation=observation,
                                 card=card, decision=decision,
                                 checkpoint=SimpleNamespace(checkpoint_id="checkpoint-01", evidence_refs=[]),
                                 decision_issue=None, provider_interactions=[], provider_warnings=[])
    run = SimpleNamespace(state=state, plan=plan, run_dir=run_dir)

    def attention():
        return ChangeDriverResult.attention(run, explanation, "workflow.needs_human", "人工边界", ())

    explanation = build_agent_explanation(run_dir, state, plan, status_projection=projection)
    result = attention()
    assert result.exit_code == 2 and result.reason_code == "workflow.needs_human"
    assert explanation.reason.startswith("原告警") and result.safe_actions == ("human.review",)
    if case in {"current", "security", "limit", "required", "mixed"}:
        assert path in explanation.reason and path in result.message and "人工核对" in result.message
        assert ("断言" in result.message) == (case != "current")
        assert ("可能还有" in result.message) == (case == "limit")
        assert "不可信原文" not in explanation.reason + result.message
        explanation.run_id = "other"
        assert attention().message == "人工边界"
    else:
        assert explanation.reason == "原告警" and result.message == "人工边界"
        decision.reason = "命中高风险路径：src/example.py。请人工核对这些文件的改动及影响范围。"
        explanation = build_agent_explanation(run_dir, state, plan, status_projection=projection)
        assert attention().message == "人工边界"


@pytest.mark.parametrize("case", ["human", "human_stale", "human_corrupt", "failed", "timed_out", "stopped", "termination-unconfirmed", "unconfirmed_command", "corrupt", "drift", "old_iteration"])
def test_bound_core_interruption_remains_visible_without_success(tmp_path: Path, case: str) -> None:
    run_dir = _run_dir(tmp_path)
    state = _state()
    observation = _write_valid_evidence(run_dir, _observation(), state)
    finish_path = run_dir.parent / observation.child_run / "finish-summary.json"
    finish = json.loads(finish_path.read_text(encoding="utf-8"))
    status = case if case in {"timed_out", "stopped", "termination-unconfirmed"} else "timed_out"
    if case == "failed":
        status = None
    finish.update(finish_status="needs_human", verification_passed=False,
                  iterations=[{"iteration": 2 if case == "old_iteration" else 1, "reviewer_status": "skipped"}],
                  verification_results=[{"iteration": 1, "run_id": observation.child_run,
                    "workspace_fingerprint": "2" * 64 if case == "drift" else "1" * 64,
                    "interruption_status": status, "skipped_commands": ["check"],
                    "results": [{"interruption_status": "termination-unconfirmed"}] if case == "unconfirmed_command" else []}])
    finish["evidence_freshness"] = {"fresh": False, "issues": ["trusted_review_missing"],
                                   "current_workspace_fingerprint": "1" * 64}
    assert observation.workspace_fingerprint != "1" * 64
    if case.startswith("human"):
        finish.update(verification_passed=True, verification_results=[], iterations=[])
        finish["evidence_freshness"] = {"fresh": case != "human_stale"}
    observation = _bind_human_finish(run_dir, observation, finish)
    if case in {"corrupt", "human_corrupt"}:
        finish_path.write_text("{}", encoding="utf-8")
    evidence = build_supervisor_evidence(run_dir, state, observation, _plan())
    core = evidence[-1]
    if case == "human":
        assert core.status == "passed"
        assert "等待人工确认" in core.detail
        assert "中断" not in core.detail
        return
    assert core.status != "passed"
    if case == "failed":
        assert "验证未通过，请查看该次验证日志" in core.detail
        assert "中断" not in core.detail
        card = _build_status_card(
            run_dir, state, _plan(), observation=observation, checkpoint=None,
            next_step=None, workspace_checked=True,
            live_workspace=SimpleNamespace(fingerprint="3" * 64, changed_files=[], untracked_files=[]),
            provider_rows=[], worker_label="已结束", live_child_checked=True,
        )
        assert card.workspace_current is False
        assert card.phase == "needs_human"
        assert card.allowed_actions == ["human"]
        assert card.commit_recommended is False
        assert card.integrity_warning
        return
    if case in {"corrupt", "drift", "old_iteration", "human_stale", "human_corrupt"}:
        assert "Core 验证中断" not in core.detail
    else:
        expected = "termination-unconfirmed" if case == "unconfirmed_command" else case
        assert f"Core 验证中断：{expected}" in core.detail
        assert "后续 1 条验证未运行；本轮 Reviewer 未运行" in core.detail


def test_supervisor_evidence_marks_machine_observation_without_refs_unverified(
    tmp_path: Path,
) -> None:
    run_dir = _run_dir(tmp_path)
    state = _state()
    observation = _observation().model_copy(
        update={
            "authority": "fake_worker",
            "evidence_refs": [],
            "evidence_sha256": {},
            "verification": "passed",
            "risk": "passed",
            "review": "passed",
            "work_item_completed": True,
            "all_work_items_completed": True,
        }
    )

    evidence = build_supervisor_evidence(run_dir, state, observation, _plan())

    assert [item.label for item in evidence] == [
        "Worker 执行",
        "计划范围（Worker 后）",
        "计划范围（Core 后）",
        "核心完成",
    ]
    assert [item.status for item in evidence] == [
        "unverified",
        "unverified",
        "unverified",
        "unverified",
    ]
    assert all("evidence_refs" in item.detail for item in evidence)


@pytest.mark.parametrize(
    "tamper",
    [
        "remove_child",
        "wrong_child_binding",
        "wrong_scope_digest",
        "invalid_scope",
        "scope_hash",
        "execution_hash",
        "finish_hash",
    ],
)
def test_supervisor_evidence_never_guesses_tampered_artifacts(
    tmp_path: Path,
    tamper: str,
) -> None:
    run_dir = _run_dir(tmp_path)
    state = _state()
    observation = _observation()
    observation = _write_valid_evidence(run_dir, observation, state)

    if tamper == "remove_child":
        (run_dir / _child_ref(observation)).unlink()
    elif tamper == "wrong_child_binding":
        path = run_dir / _child_ref(observation)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["operation_id"] = "different-operation"
        path.write_text(json.dumps(payload), encoding="utf-8")
    elif tamper == "wrong_scope_digest":
        original = _scope_ref(observation, "post-worker")
        wrong = run_dir / "plan-scope/post-worker-0000000000000000000000000000000000000000000000000000000000000000.json"
        wrong.parent.mkdir(parents=True, exist_ok=True)
        wrong.write_bytes((run_dir / original).read_bytes())
        (run_dir / original).unlink()
        observation = observation.model_copy(
            update={
                "evidence_refs": [
                    wrong.relative_to(run_dir).as_posix()
                    if ref == original
                    else ref
                    for ref in observation.evidence_refs
                ]
            }
        )
    else:
        child_dir = run_dir.parent / str(observation.child_run)
        if tamper == "invalid_scope":
            path = run_dir / _scope_ref(observation, "post-core")
            path.write_text('{"status":"success","violations":[]}', encoding="utf-8")
        elif tamper == "scope_hash":
            path = run_dir / _scope_ref(observation, "post-core")
            path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        elif tamper == "execution_hash":
            path = (
                child_dir
                / "executions"
                / "worker"
                / str(observation.operation_id)
                / "execution.json"
            )
            path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        else:
            path = child_dir / "finish-summary.json"
            path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    evidence = build_supervisor_evidence(run_dir, state, observation, _plan())

    assert all(item.status != "passed" for item in evidence if (
        (tamper in {"remove_child", "wrong_child_binding"} and item.label in {"Worker 执行", "核心完成"})
        or (tamper == "wrong_scope_digest" and item.label == "计划范围（Worker 后）")
        or (tamper == "invalid_scope" and item.label == "计划范围（Core 后）")
        or (tamper == "scope_hash" and item.label == "计划范围（Core 后）")
        or (tamper == "execution_hash" and item.label == "Worker 执行")
        or (tamper == "finish_hash" and item.label == "核心完成")
    ))


def _run_dir(tmp_path: Path) -> Path:
    run_dir = tmp_path / "workspace" / "runs" / "agent-run"
    run_dir.mkdir(parents=True)
    return run_dir


def _state() -> AgentState:
    return AgentState(
        run_id="agent-run",
        task_id="task-01",
        repository_id="repo-01",
        phase="ready",
        current_work_item="W1",
    )


def _plan(paths: list[str] | None = None) -> AgentPlan:
    return AgentPlan(
        task_id="task-01",
        user_goal="修复问题",
        work_items=[
            AgentWorkItem(
                work_item_id="W1",
                objective="修改示例文件",
                allowed_paths=paths or ["src/example.py"],
                forbidden_paths=["secrets/**"],
            )
        ],
    )


def _observation() -> AgentObservation:
    return AgentObservation(
        observation_id="observation-01",
        work_item_id="W1",
        child_run="child-01",
        operation_id="operation-01",
        machine_summary="已完成机器对账",
        workspace_fingerprint="0" * 64,
        changed_files=["src/example.py"],
        evidence_refs=[
            f"children/{canonical_digest({'child': 'child-01', 'operation_id': 'operation-01'})}.json",
            _scope_ref_for_ids("operation-01", "post-worker"),
            _scope_ref_for_ids("operation-01", "post-core"),
        ],
        authority="machine_reconcile",
    )


def _write_valid_evidence(
    run_dir: Path,
    observation: AgentObservation,
    state: AgentState,
) -> AgentObservation:
    assert observation.child_run is not None
    assert observation.operation_id is not None
    child_dir = run_dir.parent / observation.child_run
    execution_path = (
        child_dir
        / "executions"
        / "worker"
        / observation.operation_id
        / "execution.json"
    )
    execution_path.parent.mkdir(parents=True, exist_ok=True)
    execution_bytes = (
        ExecutionLease(
            run_id=observation.child_run,
            execution_id=observation.operation_id,
            step="worker",
            owner_pid=1,
            started_at="2026-08-20T00:00:00+00:00",
            last_heartbeat="2026-08-20T00:00:01+00:00",
            lease_expires_at="2026-08-20T00:00:11+00:00",
            deadline="2026-08-20T00:01:00+00:00",
            status="completed",
            returncode=0,
            finished_at="2026-08-20T00:00:01+00:00",
        ).model_dump_json(indent=2)
        + "\n"
    ).encode()
    execution_path.write_bytes(execution_bytes)
    finish_bytes = (
        json.dumps(
            {
                "run_id": observation.child_run,
                "finish_status": "ready_to_commit",
                "verification_passed": True,
                "latest_verification_failed": False,
                "artifact_integrity": {"valid": True},
                "evidence_freshness": {"fresh": True},
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    ).encode()
    (child_dir / "finish-summary.json").write_bytes(finish_bytes)
    child_path = run_dir / _child_ref(observation)
    child_path.parent.mkdir(parents=True, exist_ok=True)
    child_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "authority": "child_binding_summary",
                "agent_run_id": state.run_id,
                "work_item_id": state.current_work_item,
                "child_run": observation.child_run,
                "operation_id": observation.operation_id,
                "worker": {
                    "runner_status": "success",
                    "lease_status": "completed",
                    "execution_artifact": (
                        f"executions/worker/{observation.operation_id}/execution.json"
                    ),
                    "execution_sha256": hashlib.sha256(execution_bytes).hexdigest(),
                },
                "core": {
                    "status": "success",
                    "current_step": "done",
                    "finish_status": "ready_to_commit",
                    "finish_sha256": hashlib.sha256(finish_bytes).hexdigest(),
                },
            }
        ),
        encoding="utf-8",
    )
    scope = ScopeConfig(
        allowed_paths=observation.changed_files,
        forbidden_paths=["secrets/**"],
    )
    for stage in ("post-worker", "post-core"):
        path = run_dir / _scope_ref(observation, stage)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                ScopeGateResult(
                    status="success",
                    iteration=1,
                    phase="pre_verification",
                    scope_policy_sha256=scope_policy_sha256(scope),
                    expected_head_sha="a" * 40,
                    current_head_sha="a" * 40,
                    allowed_paths=list(scope.allowed_paths),
                    forbidden_paths=list(scope.forbidden_paths),
                    changed_files=observation.changed_files,
                ).model_dump(mode="json")
            ),
            encoding="utf-8",
        )
    return observation.model_copy(
        update={
            "evidence_sha256": {
                ref: hashlib.sha256((run_dir / ref).read_bytes()).hexdigest()
                for ref in observation.evidence_refs
            }
        }
    )


def _child_ref(observation: AgentObservation) -> str:
    assert observation.child_run is not None
    assert observation.operation_id is not None
    return (
        "children/"
        f"{canonical_digest({'child': observation.child_run, 'operation_id': observation.operation_id})}.json"
    )


def _scope_ref(observation: AgentObservation, stage: str) -> str:
    assert observation.operation_id is not None
    return _scope_ref_for_ids(observation.operation_id, stage)


def _scope_ref_for_ids(operation_id: str, stage: str) -> str:
    return (
        f"plan-scope/{stage}-"
        f"{canonical_digest({'operation_id': operation_id, 'stage': stage})}.json"
    )


def _bind_human_finish(run_dir: Path, observation: AgentObservation, finish: dict) -> AgentObservation:
    finish_path = run_dir.parent / observation.child_run / "finish-summary.json"
    finish_path.write_text(json.dumps(finish), encoding="utf-8")
    summary_path = run_dir / _child_ref(observation)
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary["core"].update(status="needs_human", finish_status="needs_human",
                           finish_sha256=hashlib.sha256(finish_path.read_bytes()).hexdigest())
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    return observation.model_copy(update={"evidence_sha256": {
        **observation.evidence_sha256, _child_ref(observation): hashlib.sha256(summary_path.read_bytes()).hexdigest(),
    }})
