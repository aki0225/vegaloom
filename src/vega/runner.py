from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import uuid4

from .execution_control import (
    ExecutionController,
    RunnerExecutionContext,
    run_owned_process,
)
from .execution_output import MAX_JSONL_LINE_CHARS
from .execution_paths import ExecutionPathGuard
from .codex_mcp_isolation import (
    ISOLATED_CODEX_FEATURE_ARGS,
    CodexMcpIsolationError,
    build_mcp_disable_overrides,
)
from .project_config import CodexExecOptions
from .redaction import redact_text
from .worker_temp import prepare_single_writer_environment


if TYPE_CHECKING:
    from .worker_checks import WorkerChecks

RunnerStatus = Literal["success", "error", "timed_out", "stopped", "skipped"]
_JSONL_SANITIZATION_FAILURE_TYPES = {
    "vega.invalid_jsonl",
    "vega.oversized_jsonl",
    "vega.redaction_failed",
    "vega.redaction_unavailable",
}


@dataclass
class RunnerResult:
    status: RunnerStatus
    output: str
    error: str | None = None
    command: list[str] | None = None
    termination_unconfirmed: bool = False
    worker_checks: WorkerChecks | None = None

    def __post_init__(self) -> None:
        self.output = redact_text(self.output)
        self.error = redact_text(self.error) if self.error is not None else None
        if self.command is not None:
            self.command = [redact_text(item) for item in self.command]


@dataclass(frozen=True)
class _FinalMessageScan:
    message: str | None
    complete: bool
    sanitization_failed: bool = False


class Runner(Protocol):
    def run(
        self,
        prompt: str,
        repo_path: Path,
        *,
        sandbox: str,
        timeout_seconds: int,
        execution_context: RunnerExecutionContext | None = None,
    ) -> RunnerResult:
        ...


class _CodexJsonlProgress:
    """从 Codex JSONL 中提取最终消息，并只发出无正文的安全进度事件。"""

    _EVENT_TYPES = {
        "thread.started",
        "turn.started",
        "turn.completed",
        "turn.failed",
        "item.started",
        "item.updated",
        "item.completed",
        "error",
    }

    def __init__(self, context: RunnerExecutionContext) -> None:
        self._reporter = context.progress_reporter
        self._step = context.step if context.step in {"worker", "reviewer"} else "runner"
        self._started_at = time.monotonic()

    def observe(self, line: str) -> None:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        event_type = event.get("type")
        if not isinstance(event_type, str) or event_type not in self._EVENT_TYPES:
            return
        if event_type == "turn.started":
            self._emit("turn_started")
        elif event_type == "turn.completed":
            self._emit("turn_completed")
        elif event_type in {"turn.failed", "error"}:
            self._emit("turn_failed")
        elif event_type.startswith("item."):
            self._observe_item(event_type, event.get("item"))

    def _observe_item(self, event_type: str, item: object) -> None:
        if not isinstance(item, dict):
            return
        item_type = item.get("type")
        if not isinstance(item_type, str):
            return
        if event_type == "item.completed" and item_type == "agent_message":
            return
        handlers = {
            "command_execution": self._observe_command,
            "file_change": self._observe_file_change,
            "todo_list": self._observe_plan,
            "mcp_tool_call": self._observe_tool,
            "collab_tool_call": self._observe_tool,
            "web_search": self._observe_tool,
        }
        handler = handlers.get(item_type)
        if handler is not None:
            handler(event_type, item)

    def _observe_command(self, event_type: str, item: dict[str, object]) -> None:
        if event_type == "item.started":
            self._emit("command_started")
        elif event_type == "item.completed":
            status = item.get("status")
            if status is not None and not isinstance(status, str):
                return
            failed = isinstance(status, str) and status in {"failed", "declined"}
            self._emit("command_failed" if failed else "command_completed")

    def _observe_file_change(self, event_type: str, item: dict[str, object]) -> None:
        if event_type != "item.completed":
            return
        status = item.get("status")
        if status is not None and not isinstance(status, str):
            return
        failed = isinstance(status, str) and status == "failed"
        self._emit("file_change_failed" if failed else "file_changed")

    def _observe_plan(self, event_type: str, item: dict[str, object]) -> None:
        del item
        if event_type in {"item.started", "item.updated"}:
            self._emit("plan_updated")

    def _observe_tool(self, event_type: str, item: dict[str, object]) -> None:
        if event_type == "item.started":
            self._emit("tool_started")
        elif event_type == "item.completed":
            status = item.get("status")
            if status is not None and not isinstance(status, str):
                return
            failed = isinstance(status, str) and status == "failed"
            self._emit("tool_failed" if failed else "tool_completed")

    def _emit(self, event: str) -> None:
        reporter = self._reporter
        if reporter is None:
            return
        try:
            reporter(f"{self._step}.{event}", int(time.monotonic() - self._started_at))
        except Exception:  # noqa: BLE001 - 进度输出失败不能改变 runner 结果
            self._reporter = None


def _extract_final_agent_message(output: str) -> _FinalMessageScan:
    """从完整 JSONL 输出提取最后一条合法 agent_message，并标记扫描完整性。"""

    final_message: str | None = None
    complete = True
    sanitization_failed = False
    start = 0
    output_length = len(output)
    while start < output_length:
        newline = output.find("\n", start)
        line_end = output_length if newline < 0 else newline
        line_length = line_end - start
        # 先检查长度再切片，避免异常巨型单行产生不受控的临时副本。
        if line_length > MAX_JSONL_LINE_CHARS:
            complete = False
            if newline < 0:
                break
            start = newline + 1
            continue
        message, line_sanitization_failed = _scan_jsonl_agent_message(output[start:line_end])
        if line_sanitization_failed:
            complete = False
            sanitization_failed = True
        elif message is not None:
            final_message = message
        if newline < 0:
            break
        start = newline + 1
    return _FinalMessageScan(
        message=final_message,
        complete=complete,
        sanitization_failed=sanitization_failed,
    )


def _scan_jsonl_agent_message(line: str) -> tuple[str | None, bool]:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None, False
    if not isinstance(event, dict):
        return None, False
    event_type = event.get("type")
    if isinstance(event_type, str) and event_type in _JSONL_SANITIZATION_FAILURE_TYPES:
        return None, True
    if event_type != "item.completed":
        return None, False
    item = event.get("item")
    if not isinstance(item, dict) or item.get("type") != "agent_message":
        return None, False
    text = item.get("text")
    return (text, False) if isinstance(text, str) and text.strip() else (None, False)


class NoneRunner:
    def run(
        self,
        prompt: str,
        repo_path: Path,
        *,
        sandbox: str,
        timeout_seconds: int,
        execution_context: RunnerExecutionContext | None = None,
    ) -> RunnerResult:
        return RunnerResult(
            status="skipped",
            output="",
            error="runner=none，仅生成 prompt，不调用外部 AI。",
            command=[],
        )


class CodexExecRunner:
    """通过 codex exec 启动短生命周期隔离会话。

    reviewer 默认使用 read-only sandbox；worker 只在 auto 模式中使用 workspace-write。
    这里不传 bypass sandbox / bypass approval，避免把自动 loop 变成无边界执行器。
    """

    def __init__(
        self,
        executable: str = "codex",
        options: CodexExecOptions | None = None,
        output_schema: dict[str, Any] | None = None,
        *,
        single_writer: bool = False,
        isolate_mcp: bool = False,
    ) -> None:
        self.executable = executable
        self.options = options or CodexExecOptions()
        self.output_schema = output_schema
        self.single_writer = single_writer
        self.isolate_mcp = isolate_mcp or single_writer

    def _prepare_command(
        self,
        repo_path: Path,
        sandbox: str,
        context: RunnerExecutionContext,
        timeout_seconds: int,
    ) -> tuple[list[str] | None, RunnerResult | None]:
        resolved = shutil.which(self.executable)
        if not resolved:
            command = [self.executable, "exec"]
            error = f"未找到 {self.executable}，无法启动 codex exec。"
            _record_preflight_failure(context, command, timeout_seconds, error)
            return None, RunnerResult(
                status="error",
                output="",
                error=error,
                command=command,
            )

        command = [
            resolved,
            "exec",
            "--cd",
            str(repo_path.resolve()),
            "--sandbox",
            sandbox,
            "--config",
            "notify=[]",
            *ISOLATED_CODEX_FEATURE_ARGS,
        ]
        mcp_overrides: tuple[str, ...] = ()
        if self.isolate_mcp:
            try:
                mcp_overrides = build_mcp_disable_overrides(
                    resolved,
                    repo_path,
                    profile=self.options.profile,
                )
            except CodexMcpIsolationError as exc:
                error = str(exc)
                _record_preflight_failure(context, command, timeout_seconds, error)
                return None, RunnerResult(
                    status="error",
                    output="",
                    error=error,
                    command=command,
                )
        if self.single_writer:
            # Supervisor 只允许一个 Writer。目标仓库不能通过项目级 Codex 配置
            # 再启用子代理并发写入或网络。额外可写根由当前 execution
            # 在启动前收敛为唯一的 Worker 临时目录。
            command.extend(
                [
                    "--config",
                    "sandbox_workspace_write.network_access=false",
                    "--disable",
                    "multi_agent",
                    "--disable",
                    "multi_agent_v2",
                ]
            )
        for override in mcp_overrides:
            command.extend(["--config", override])
        if self.options.profile:
            command.extend(["--profile", self.options.profile])
        if self.options.model:
            command.extend(["--model", self.options.model])
        if self.options.reasoning_effort:
            command.extend(
                [
                    "--config",
                    f'model_reasoning_effort="{self.options.reasoning_effort}"',
                ]
            )
        if self.options.ephemeral:
            command.append("--ephemeral")
        return command, None

    def run(
        self,
        prompt: str,
        repo_path: Path,
        *,
        sandbox: str,
        timeout_seconds: int,
        execution_context: RunnerExecutionContext | None = None,
    ) -> RunnerResult:
        standalone_root = Path.cwd()
        context = execution_context or RunnerExecutionContext(
            execution_root=standalone_root,
            execution_dir=standalone_root
            / "runs"
            / "_standalone-executions"
            / f"codex-{uuid4().hex[:12]}",
            run_id="standalone-runner",
            step="codex-exec",
        )
        command, failure = self._prepare_command(
            repo_path,
            sandbox,
            context,
            timeout_seconds,
        )
        if failure is not None:
            return failure
        assert command is not None
        environment = {"PYTHONDONTWRITEBYTECODE": "1"}
        if self.single_writer:
            error = prepare_single_writer_environment(command, environment, context)
            if error is not None:
                _record_preflight_failure(context, command, timeout_seconds, error)
                return RunnerResult(
                    status="error",
                    output="",
                    error=error,
                    command=command,
                )
        if self.output_schema is not None:
            schema_path = context.execution_dir / "output-schema.json"
            try:
                path_guard = ExecutionPathGuard(
                    context.execution_root,
                    context.execution_dir,
                )
                path_guard.prepare()
                path_guard.validate_artifact(schema_path)
                schema_path.write_text(
                    json.dumps(
                        self.output_schema,
                        ensure_ascii=False,
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                    newline="\n",
                )
            except (OSError, TypeError, ValueError) as exc:
                error = (
                    "无法写入 codex exec output schema："
                    f"{type(exc).__name__}"
                )
                _record_preflight_failure(
                    context,
                    command,
                    timeout_seconds,
                    error,
                )
                return RunnerResult(
                    status="error",
                    output="",
                    error=error,
                    command=command,
                )
            command.extend(["--output-schema", str(schema_path.resolve())])
        command.append("--json")
        command.append("-")
        prompt = redact_text(prompt)
        progress = _CodexJsonlProgress(context)
        context = replace(
            context,
            output_line_observer=progress.observe,
            capture_stderr_separately=True,
        )
        result = run_owned_process(
            command,
            prompt,
            repo_path,
            timeout_seconds,
            context,
            environment=environment,
        )
        status = result.status
        error = result.error
        final_scan = _extract_final_agent_message(result.output)
        output = final_scan.message if final_scan.complete and final_scan.message else ""
        if status == "success" and (
            final_scan.message is None or not final_scan.complete
        ):
            status = "error"
            error = (
                "codex exec JSONL 包含无效或无法安全脱敏的行，无法确认最终 agent_message。"
                if final_scan.sanitization_failed
                else "codex exec JSONL 包含超出终态扫描上限的行，无法确认最终 agent_message。"
                if not final_scan.complete
                else "codex exec JSONL 未包含最终 agent_message。"
            )
        return RunnerResult(
            status=status,
            output=output,
            error=error,
            command=command,
            termination_unconfirmed=getattr(result, "termination_unconfirmed", False),
        )


def _record_preflight_failure(
    context: RunnerExecutionContext,
    command: list[str],
    timeout_seconds: int,
    error: str,
) -> None:
    """在子进程启动前失败时也留下与 operation 绑定的终态执行证据。"""

    try:
        controller = ExecutionController(context)
        controller.prepare(command, timeout_seconds)
        controller.finish("error", reason=error, returncode=None)
    except (OSError, ValueError):
        # Artifact 路径本身不可信时不能伪造终态；上层会保守保留 Writer binding。
        return


def make_runner(
    name: str,
    options: CodexExecOptions | None = None,
    *,
    output_schema: dict[str, Any] | None = None,
) -> Runner:
    normalized = name.strip().lower()
    if normalized in {"none", "prompt-only"}:
        return NoneRunner()
    if normalized in {"codex-exec", "codex"}:
        return CodexExecRunner(
            options=options,
            output_schema=output_schema,
        )
    raise ValueError(f"不支持的 runner：{name}")
