from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from .agent_cli_interaction import InteractionPumpUpdate, ProviderInteractionPump, TerminalApprovalPrompt
from .agent_change_presentation import redact_change_message
from .agent_provider import AgentProvider
from .agent_provider_adapter import SupervisorAgentProviderAdapter
from .agent_recovery import SupervisorAgentRecovery
from .agent_run import AgentRun
from .agent_runtime_support import load_agent_bundle, load_agent_bundle_with_context
from .loop_runtime import LoopAutomationRuntime
from .provider_session import close_pending_interactions
from .project_config_provider import provider_cli_available
from .run_utils import resolve_run_dir


InteractionReporter = Callable[[InteractionPumpUpdate], None]
EventReporter = Callable[[str], None]


def change_phase_step_limit(workspace: Path, current: AgentRun) -> int:
    """阶段保险上限覆盖逐次派发和恢复，不替代各入口的真实合同预算。"""
    if current.state.contract_revision is None:
        return 12
    _, _, _, _, context = load_agent_bundle_with_context(workspace, current.run_dir.name)
    assert context is not None
    envelope = context.contract.authority_envelope
    # 使用完整批准计划，避免随着工作项完成而缩小当前循环的上限。
    items = len(context.execution_plan.work_items)
    attempts = items * (1 + envelope.max_repair_rounds)
    return 12 + 2 * (attempts + envelope.max_auto_replans) + items * envelope.max_verification_retries


@dataclass(frozen=True)
class ProviderOperationBoundary:
    run: AgentRun
    update: InteractionPumpUpdate
    stop_unconfirmed: bool = False


def ensure_change_provider_ready(provider: AgentProvider) -> None:
    if provider_cli_available(provider):
        return
    label = "Claude Code CLI" if provider == "claude" else "Codex CLI"
    raise ValueError(f"当前 PATH 中未找到 {label}；请先安装并登录。")


def run_change_worker(
    workspace: Path, current: AgentRun, provider: AgentProvider, *,
    persistent_sessions: bool, timeout_seconds: int,
    progress_reporter: Callable[[str, int], None] | None,
    interaction_reporter: InteractionReporter | None, event_reporter: EventReporter | None,
) -> AgentRun | ProviderOperationBoundary:
    """把 Worker 调用接到既有进程交互边界；权限只读取 Run 已绑定选择。"""
    adapter = SupervisorAgentProviderAdapter(
        workspace, provider=provider, persistent_sessions=persistent_sessions,
        loop_runtime=LoopAutomationRuntime(
            workspace.resolve(), timeout_seconds=timeout_seconds, progress_reporter=progress_reporter,
        ),
        progress_reporter=progress_reporter, event_reporter=event_reporter,
    )
    return run_provider_operation(
        workspace, current, provider,
        lambda: adapter.run_attempt(current.run_dir.name, timeout_seconds=timeout_seconds),
        interaction_reporter=interaction_reporter, event_reporter=event_reporter,
    )


def run_provider_operation(
    workspace: Path,
    current: AgentRun,
    provider: AgentProvider,
    operation: Callable[[], AgentRun],
    *,
    interaction_reporter: InteractionReporter | None,
    event_reporter: EventReporter | None,
) -> AgentRun | ProviderOperationBoundary:
    """运行 Provider；完整 TTY 请求可等待响应，其余继续使用既有停止边界。"""

    if provider == "claude":
        return operation()
    return _run_codex_operation(
        workspace,
        current,
        operation,
        interaction_reporter=interaction_reporter,
        event_reporter=event_reporter,
    )


def _run_codex_operation(
    workspace: Path,
    current: AgentRun,
    operation: Callable[[], AgentRun],
    *,
    interaction_reporter: InteractionReporter | None,
    event_reporter: EventReporter | None,
) -> AgentRun | ProviderOperationBoundary:
    results: queue.SimpleQueue[
        tuple[AgentRun | None, BaseException | None]
    ] = queue.SimpleQueue()
    _start_operation_thread(current, operation, results)
    pump = ProviderInteractionPump(
        current.run_dir,
        prompt=interaction_reporter if isinstance(interaction_reporter, TerminalApprovalPrompt) else None,
    )
    boundary: InteractionPumpUpdate | None = None
    stop_deadline: float | None = None
    try:
        while True:
            completed = _completed_operation(results)
            if completed is not None:
                result, error = completed
                if boundary is not None:
                    return _boundary(workspace, current, boundary, operation_completed=True)
                if error is not None:
                    raise error
                assert result is not None
                return result
            if boundary is None:
                update = _redacted_update(pump.poll())
                _report_interaction(update, interaction_reporter)
                if update.status == "attention":
                    boundary = update
                    stop_confirmed = _request_stop(
                        workspace,
                        current.run_dir.name,
                        update.message or "Provider 交互需要人工处理",
                        event_reporter,
                        interaction_id=update.interaction_id,
                    )
                    if not stop_confirmed:
                        boundary = replace(
                            boundary,
                            message=(
                                f"{boundary.message or 'Provider 交互需要人工处理'} "
                                "停止请求未确认。"
                            ),
                        )
                    stop_deadline = time.monotonic() + 15
            elif stop_deadline is not None and time.monotonic() >= stop_deadline:
                return _boundary(
                    workspace,
                    current,
                    boundary,
                    stop_unconfirmed=True,
                )
            time.sleep(0.05)
    except KeyboardInterrupt:
        _request_stop(
            workspace,
            current.run_dir.name,
            "用户中断 `vega change`，请求停止当前 Provider execution",
            event_reporter,
        )
        raise
    finally:
        pump.close()


def _start_operation_thread(
    current: AgentRun,
    operation: Callable[[], AgentRun],
    results: queue.SimpleQueue[
        tuple[AgentRun | None, BaseException | None]
    ],
) -> None:
    def invoke() -> None:
        try:
            results.put((operation(), None))
        except BaseException as exc:  # noqa: BLE001 - 回传到主线程统一处理
            results.put((None, exc))

    threading.Thread(
        target=invoke,
        name=f"vega-change-{current.run_dir.name}",
        daemon=True,
    ).start()


def _completed_operation(
    results: queue.SimpleQueue[
        tuple[AgentRun | None, BaseException | None]
    ],
) -> tuple[AgentRun | None, BaseException | None] | None:
    try:
        return results.get_nowait()
    except queue.Empty:
        return None


def _request_stop(
    workspace: Path,
    run: str,
    reason: str,
    event_reporter: EventReporter | None,
    *,
    interaction_id: str | None = None,
) -> bool:
    safe_reason = redact_change_message(reason)
    stop_confirmed = True
    try:
        SupervisorAgentRecovery(workspace).stop(run, reason=safe_reason)
    except (FileNotFoundError, OSError, ValueError) as exc:
        stop_confirmed = False
        if event_reporter is not None:
            event_reporter(redact_change_message(f"停止请求未确认：{exc}"))
    try:
        close_pending_interactions(
            resolve_run_dir(workspace, run),
            interaction_id=interaction_id,
        )
    except (OSError, ValueError) as exc:
        stop_confirmed = False
        if event_reporter is not None:
            event_reporter(redact_change_message(f"待响应请求关闭未确认：{exc}"))
    return stop_confirmed


def _boundary(
    workspace: Path,
    current: AgentRun,
    update: InteractionPumpUpdate,
    *,
    stop_unconfirmed: bool = False,
    operation_completed: bool = False,
) -> ProviderOperationBoundary:
    # 发布者已退出操作才补关原请求；清理完成不代表进程停止已确认。
    if operation_completed and update.interaction_id is not None:
        try:
            close_pending_interactions(current.run_dir, interaction_id=update.interaction_id)
        except (OSError, ValueError) as exc:
            update = replace(update, message=(
                f"{update.message or 'Provider 交互需要人工处理'} "
                f"待响应请求关闭未确认：{redact_change_message(str(exc))}"
            ))
    run_dir, state, plan, _ = load_agent_bundle(
        workspace,
        current.run_dir.name,
    )
    return ProviderOperationBoundary(
        run=AgentRun(run_dir=run_dir, state=state, plan=plan),
        update=_redacted_update(update),
        stop_unconfirmed=stop_unconfirmed,
    )


def _report_interaction(
    update: InteractionPumpUpdate,
    reporter: InteractionReporter | None,
) -> None:
    if reporter is not None and update.status != "idle":
        reporter(_redacted_update(update))


def _redacted_update(update: InteractionPumpUpdate) -> InteractionPumpUpdate:
    return replace(
        update,
        summary=_redact_optional(update.summary),
        message=_redact_optional(update.message),
    )


def _redact_optional(value: str | None) -> str | None:
    return redact_change_message(value) if value is not None else None
