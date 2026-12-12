from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from .agent_contract import AgentObservation, AgentState
from .agent_child_status import read_live_child_stage
from .agent_persistence import AgentArtifactError, load_agent_state, read_agent_trace
from .agent_operation import bound_operation_kind, matches_worker_dispatch
from .execution_paths import ExecutionPathGuard
from .progress import PROGRESS_ARTIFACT, PROGRESS_VERSION, RunProgressLog, safe_run_id
from .run_utils import resolve_runs_root


AGENT_PHASE_STATUS = {
    "planning": "created",
    "awaiting_approval": "paused",
    "ready": "paused",
    "acting": "running",
    "observing": "running",
    "needs_human": "needs_human",
    "finalizing": "running",
    "completed": "success",
    "stopped": "stopped",
}
_TRACE_PROGRESS = {
    "environment_prepare_started": ("environment_prepare", "started"),
    "environment_prepare_completed": ("environment_prepare", "completed"),
    "environment_prepare_failed": ("environment_prepare", "failed"),
    "agent_started": ("agent", "started"),
    "change_run_started": ("agent", "started"),
    "planning_run_started": ("agent", "planning_run_started"),
    "planning_turn_started": ("agent", "planning_turn_started"),
    "planning_stop_requested": ("agent", "planning_stop_requested"),
    "planning_proposal_created": ("agent", "planning_proposal_created"),
    "contract_compilation_completed": ("agent", "contract_compilation_completed"),
    "contract_compilation_rejected": ("agent", "contract_compilation_rejected"),
    "bounded_approval_rejected": ("agent", "bounded_approval_rejected"),
    "planning_retry_required": ("agent", "planning_retry_required"),
    "planning_blocked": ("agent", "planning_blocked"),
    "planning_stopped": ("agent", "planning_stopped"),
    "planning_task_card_resumed": ("agent", "planning_task_card_resumed"),
    "plan_approved": ("agent", "plan_updated"),
    "change_contract_approved": ("agent", "plan_updated"),
    "plan_revised": ("agent", "plan_updated"),
    "plan_invalidated_by_steer": ("agent", "plan_updated"),
    "worker_dispatch_committed": ("worker", "started"),
    "worker_dispatch_reconciled": ("worker", "binding_reconciled"),
    "candidate_bound": ("agent", "candidate_bound"),
    "candidate_accepted": ("agent", "checkpoint_accepted"),
    "candidate_restored_for_repair": ("agent", "candidate_restored"),
    "verification_retry_committed": ("verification", "retry_started"),
    "core_evidence_recheck_committed": ("agent", "evidence_recheck_started"),
    "supervisor_next": ("agent", "supervisor_next"),
    "supervisor_repair": ("agent", "supervisor_repair"),
    "supervisor_replan": ("agent", "supervisor_replan"),
    "supervisor_human": ("agent", "supervisor_human"),
    "supervisor_finalize": ("agent", "supervisor_finalize"),
    "agent_paused": ("agent", "agent_paused"),
    "agent_resumed": ("agent", "agent_resumed"),
    "agent_stopped": ("agent", "agent_stopped"),
    "agent_handoff_created": ("agent", "agent_handoff_created"),
    "agent_recovery_blocked": ("agent", "agent_recovery_blocked"),
    "agent_recovery_execution_blocked": ("agent", "agent_recovery_blocked"),
    "agent_completed": ("agent", "run_finished"),
    "task_card_resumed": ("agent", "agent_resumed"),
}
_TRACE_STATUS = {
    "agent_completed": "success",
    "agent_stopped": "stopped",
    "agent_paused": "paused",
    "supervisor_human": "needs_human",
    "agent_recovery_blocked": "needs_human",
    "agent_recovery_execution_blocked": "needs_human",
    "planning_blocked": "needs_human",
    "planning_stopped": "stopped",
    "contract_compilation_rejected": "needs_human",
}


class AgentTraceReadError(ValueError):
    """Trace 无法读取时的专用错误，便于诊断卡安全降级。"""


def load_agent_status_state(
    run_dir: Path,
    *,
    ordinary_state_exists: bool,
    include_child_projection: bool = True,
) -> dict[str, Any]:
    if ordinary_state_exists:
        raise ValueError(
            f"run `{run_dir.name}` 同时包含 state.json 与 agent-state.json；"
            "已拒绝展示竞争状态。"
        )
    try:
        state = load_agent_state(run_dir / "agent-state.json")
    except AgentArtifactError as exc:
        raise ValueError(
            f"run `{run_dir.name}` 的 agent-state.json 无法验证；"
            "已拒绝展示不完整状态。"
        ) from exc
    if state.run_id != run_dir.name:
        raise ValueError(
            "agent-state.json run_id 与 run 目录身份不一致；"
            "为避免展示错误证据链，已拒绝读取。"
        )
    # Trace 属于读取边界，即使实时 child 阶段交由共享快照采集也不能跳过。
    latest_child_run = latest_trusted_child_run(run_dir, state)
    operation_kind = bound_operation_kind(run_dir, state) if state.active_operation_id else None
    payload = {
        "_run_kind": "agent",
        "automation_mode": None,
        "run_id": state.run_id,
        "status": AGENT_PHASE_STATUS[state.phase],
        "current_step": state.phase,
        "agent_phase": state.phase,
        "agent_run_kind": state.run_kind,
        "task_id": state.task_id,
        "current_work_item": state.current_work_item,
        "active_child_run": state.active_child_run,
        "active_operation_kind": operation_kind,
        "active_planning_execution_id": state.active_planning_execution_id,
        "last_child_run": latest_child_run,
        "brief_run": latest_child_run,
        "latest_checkpoint_id": state.latest_checkpoint_id,
        "allowed_actions": list(state.allowed_actions),
        "terminal_status": state.terminal_status,
        "accepted_checkpoint_sha": state.accepted_checkpoint_sha,
        "active_candidate_sha": state.active_candidate_sha,
    }
    if include_child_projection:
        live_child_stage = (
            None if operation_kind == "environment_prepare" else read_live_child_stage(run_dir, state)
        )
        if live_child_stage is not None:
            # 这是 status 的只读投影，不回写 Agent State，也不改变父流程阶段。
            payload["live_child_stage"] = live_child_stage
    return payload


def latest_trusted_child_run(
    run_dir: Path,
    state: AgentState,
    *,
    observation: AgentObservation | None = None,
) -> str | None:
    """从当前绑定或可信 dispatch Trace 恢复最近一次真实 child。"""

    traced_execution = latest_dispatch_binding(run_dir, state)
    traced_child_run = traced_execution[0] if traced_execution is not None else None
    traced_operation_id = traced_execution[1] if traced_execution is not None else None
    if state.active_child_run is not None:
        if bound_operation_kind(run_dir, state) == "environment_prepare":
            # 控制器准备不是 Worker dispatch，不把父 run 冒充成 Core child。
            return traced_child_run
        if traced_child_run != state.active_child_run:
            raise ValueError("active child 与最近可信 dispatch Trace 不一致")
        if traced_operation_id != state.active_operation_id:
            raise ValueError("active operation 与最近可信 dispatch Trace 不一致")
        return state.active_child_run
    if observation is not None and observation.authority != "external_claim":
        if observation.child_run != traced_child_run:
            raise ValueError("可信 Observation 与最近 dispatch Trace 的 child 不一致")
        if observation.operation_id != traced_operation_id:
            raise ValueError(
                "可信 Observation 与最近 dispatch Trace 的 operation 不一致"
            )
        return observation.child_run
    return traced_child_run


def latest_dispatch_binding(
    run_dir: Path,
    state: AgentState,
) -> tuple[str, str] | None:
    """读取最近一次可验证的 Writer dispatch 绑定。

    `worker_dispatch_reconciled` 只在 recovery 已经同时拿到保留的 operation
    身份和 execution 证据时追加，因此仍然属于同一条可审计绑定链，而不是
    用 Worker 自述补写一个“看起来成功”的 dispatch。
    """

    try:
        trace_items = read_agent_trace(run_dir / "trace.jsonl")
    except (OSError, ValueError) as exc:
        raise AgentTraceReadError(
            f"Agent run `{run_dir.name}` 的 trace.jsonl 无法安全读取。"
        ) from exc
    return _latest_dispatched_execution(
        trace_items,
        expected_run_id=state.run_id,
    )


def latest_worker_dispatch_binding(
    run_dir: Path,
    state: AgentState,
) -> tuple[str, str] | None:
    """只读取最近一次真实 Worker dispatch，不把验证恢复冒充成 Worker。"""

    try:
        trace_items = read_agent_trace(run_dir / "trace.jsonl")
    except (OSError, ValueError) as exc:
        raise AgentTraceReadError(
            f"Agent run `{run_dir.name}` 的 trace.jsonl 无法安全读取。"
        ) from exc
    return _latest_dispatched_execution(
        trace_items,
        expected_run_id=state.run_id,
        events=_WORKER_EVENTS,
    )


def trusted_worker_label(
    run_dir: Path,
    state: AgentState,
    *,
    observation: AgentObservation | None,
    checkpoint_status: str | None,
) -> str:
    """为状态卡生成不越过证据边界的 Worker 标签。"""

    return trusted_worker_status(
        run_dir,
        state,
        observation=observation,
        checkpoint_status=checkpoint_status,
    )[0]


def trusted_worker_status(
    run_dir: Path,
    state: AgentState,
    *,
    observation: AgentObservation | None,
    checkpoint_status: str | None,
) -> tuple[str, str | None]:
    """同时返回 Worker 展示标签和最近可信 child，避免重复读取 Trace。"""

    try:
        if state.active_operation_id and bound_operation_kind(run_dir, state) == "environment_prepare":
            return "未启动（控制器正在准备环境）", None
        child_run = latest_trusted_child_run(
            run_dir,
            state,
            observation=observation,
        )
        return child_run or "未启动", child_run
    except AgentTraceReadError:
        if checkpoint_status != "blocked":
            raise
        # Trace 损坏时只能说明 binding 仍被保留，不能把未验证 child
        # 当成可信证据展示；详细原因由 Checkpoint 和 recovery 报告承载。
        return "未验证（保留 binding）", None


def agent_status_lines(payload: dict[str, Any]) -> list[str]:
    if payload.get("kind") != "agent":
        return []
    lines = [
        f"- Agent 阶段：`{payload['agent_phase']}`",
        f"- Work Item：`{payload.get('current_work_item') or '未记录'}`",
        f"- Checkpoint：`{payload.get('latest_checkpoint_id') or '尚无'}`",
        f"- 允许动作：`{', '.join(payload.get('allowed_actions') or []) or '无'}`",
    ]
    if payload.get("integrity_warning"):
        lines.insert(0, f"- 证据告警：{payload['integrity_warning']}")
    if payload.get("evidence_health"):
        lines.append(f"- 证据健康：`{payload['evidence_health']}`")
    if payload.get("workspace_current") is not None:
        lines.append(
            f"- Workspace 与证据一致：`{'是' if payload['workspace_current'] else '否'}`"
        )
    if payload.get("commit_recommended") is not None:
        lines.append(
            f"- 建议提交：`{'是' if payload['commit_recommended'] else '否'}`"
        )
    if payload.get("active_child_run"):
        lines.append(f"- active child：`{payload['active_child_run']}`")
    if payload.get("active_planning_execution_id"):
        value = str(payload["active_planning_execution_id"])[:12]
        lines.append(f"- active planning：`{value}`")
    if payload.get("live_child_stage"):
        lines.append(f"- Core 子流程：`{payload['live_child_stage']}`")
    if payload.get("terminal_status"):
        lines.append(f"- Finish：`{payload['terminal_status']}`")
    lines.extend(_candidate_status_lines(payload))
    lines.extend(_provider_session_status_lines(payload))
    return lines


def _candidate_status_lines(payload: dict[str, Any]) -> list[str]:
    lines = []
    if payload.get("accepted_checkpoint_sha"):
        value = str(payload["accepted_checkpoint_sha"])[:12]
        lines.append(f"- Accepted Checkpoint：`{value}`")
    if payload.get("active_candidate_sha"):
        value = str(payload["active_candidate_sha"])[:12]
        lines.append(f"- Active Candidate：`{value}`")
    return lines


def _provider_session_status_lines(payload: dict[str, Any]) -> list[str]:
    sessions = payload.get("provider_sessions")
    if not isinstance(sessions, list):
        return []
    lines: list[str] = []
    for item in sessions:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        lifecycle = item.get("lifecycle")
        owner = item.get("owner")
        if not all(isinstance(value, str) for value in (role, lifecycle, owner)):
            continue
        lines.append(
            f"- 会话 `{role}`：{lifecycle}；owner={owner}；"
            f"turns={item.get('turn_count', 0)}；"
            f"待响应={item.get('pending_interactions', 0)}"
        )
    warning = payload.get("provider_session_warning")
    if isinstance(warning, str) and warning:
        lines.append(f"- 会话状态：{warning}")
    return lines


def agent_live_stage_payload(state: dict[str, Any]) -> dict[str, str]:
    stage = state.get("live_child_stage")
    return {"live_child_stage": stage} if isinstance(stage, str) else {}


def agent_progress_items(
    workspace: Path,
    run_dir: Path,
    status_payload: dict[str, Any],
    *,
    previous_child_run: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    try:
        trace_items = read_agent_trace(run_dir / "trace.jsonl")
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"Agent run `{run_dir.name}` 的 trace.jsonl 无法安全读取。"
        ) from exc
    items = [
        progress
        for item in trace_items
        if (progress := _trace_progress_item(item)) is not None
    ]
    child_run = status_payload.get("last_child_run")
    current = None if child_run == run_dir.name else _child_progress_items(workspace, child_run)
    if current is None:
        child_run = None
    else:
        # Trace 可能先于状态更新，补读区间只能由相邻两次可信状态确定。
        if previous_child_run and previous_child_run != child_run:
            items.extend(_child_progress_items(workspace, previous_child_run) or [])
            items.extend(_between_child_progress(workspace, run_dir, trace_items, previous_child_run, child_run))
        items.extend(current)
    return sorted(items, key=lambda item: str(item.get("ts") or "")), child_run


def _between_child_progress(
    workspace: Path, run_dir: Path, trace: list[dict[str, object]], previous: str, current: str,
) -> list[dict[str, Any]]:
    try:
        bindings = list(_dispatch_bindings(trace, expected_run_id=run_dir.name))
        if len({op for _, op, _ in bindings}) != len(bindings):
            return []
        workers = [row for row in bindings if row[2]["event"] in _WORKER_EVENTS]
        children = [child for child, _, _ in workers]
        start, end = children.index(previous), children.index(current)
        if end <= start + 1 or len(set(children)) != len(children):
            return []
        path = run_dir / "trace.jsonl"
        ExecutionPathGuard(run_dir.parent, run_dir).validate_artifact(path)
        if path.stat().st_nlink != 1:
            return []
        window = workers[start:end + 1]
        versions = [item.get("state_version") for _, _, item in window]
        if not all(matches_worker_dispatch(run_dir, item) for _, _, item in window):
            return []
        if any(a >= b for a, b in zip(versions, versions[1:])):
            return []
        return [
            event for child, _, _ in window[1:-1] if child != run_dir.name
            for event in (_child_progress_items(workspace, child) or [])
        ]
    except (OSError, ValueError, TypeError):
        return []


def _child_progress_items(
    workspace: Path,
    child_run: object,
) -> list[dict[str, Any]] | None:
    if (
        not isinstance(child_run, str)
        or child_run in {"unknown-run", "[REDACTED]"}
        or safe_run_id(child_run) != child_run
    ):
        return None
    try:
        root = resolve_runs_root(workspace)
        if root is None:
            return None
        child_dir = root / child_run
        path = child_dir / PROGRESS_ARTIFACT
        ExecutionPathGuard(root, child_dir).validate_artifact(path)
        if path.exists() and path.stat().st_nlink != 1:
            return None
    except OSError:
        return None
    return [dict(item, child_run=child_run) for item in RunProgressLog(child_dir).read()]


def _trace_progress_item(item: dict[str, object]) -> dict[str, Any] | None:
    event = item.get("event")
    if not isinstance(event, str) or event not in _TRACE_PROGRESS:
        return None
    step, progress_event = _TRACE_PROGRESS[event]
    payload: dict[str, Any] = {
        "version": PROGRESS_VERSION,
        "step": step,
        "event": progress_event,
    }
    _copy_valid_timestamp(item, payload)
    child_run = item.get("child_run")
    if isinstance(child_run, str) and safe_run_id(child_run) != "unknown-run":
        payload["child_run"] = safe_run_id(child_run)
    if event in _TRACE_STATUS:
        payload["status"] = _TRACE_STATUS[event]
    return payload


def _copy_valid_timestamp(
    source: dict[str, object],
    target: dict[str, Any],
) -> None:
    timestamp = source.get("ts")
    if not isinstance(timestamp, str):
        return
    try:
        datetime.fromisoformat(timestamp)
    except ValueError:
        return
    target["ts"] = timestamp


_WORKER_EVENTS = {"worker_dispatch_committed", "worker_dispatch_reconciled"}


def _latest_dispatched_execution(
    trace_items: list[dict[str, object]],
    *,
    expected_run_id: str,
    events: set[str] | None = None,
) -> tuple[str, str] | None:
    latest_execution = None
    for child, operation, _ in _dispatch_bindings(trace_items, expected_run_id=expected_run_id, events=events):
        latest_execution = (child, operation)
    return latest_execution


def _dispatch_bindings(
    trace_items: list[dict[str, object]], *, expected_run_id: str, events: set[str] | None = None,
) -> Iterator[tuple[str, str, dict[str, object]]]:
    operation_bindings: dict[str, str] = {}
    accepted_events = events or {
        *_WORKER_EVENTS,
        "verification_retry_committed",
        "core_evidence_recheck_committed",
    }
    for item in trace_items:
        event = item.get("event")
        if event not in accepted_events:
            continue
        expected_phase = (
            "observing" if event in {"verification_retry_committed", "core_evidence_recheck_committed"}
            else "acting"
        )
        if item.get("run_id") != expected_run_id or item.get("phase") != expected_phase:
            raise ValueError("Agent operation Trace 与 Agent run 身份不一致")
        child_run = item.get("child_run")
        operation_id = item.get("operation_id")
        if (
            not isinstance(child_run, str)
            or not child_run.strip()
            or not isinstance(operation_id, str)
            or not operation_id.strip()
        ):
            raise ValueError("worker dispatch Trace 缺少完整执行绑定")
        existing_child_run = operation_bindings.setdefault(operation_id, child_run)
        if existing_child_run != child_run:
            raise ValueError("worker dispatch Trace 存在 operation 身份冲突")
        yield child_run, operation_id, item
