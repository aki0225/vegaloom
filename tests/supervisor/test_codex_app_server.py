from __future__ import annotations

import json
import hashlib
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from types import SimpleNamespace

import pytest

from vega import codex_app_server_process
from vega.codex_app_server import (
    _AppServerClient,
    _app_server_command,
)
from vega.codex_app_server_permissions import require_thread_permissions
from vega.codex_app_server_runner import (
    CodexAppServerRunner,
    _strict_output_schema,
)
from vega.codex_app_server_process import (
    AppServerInvocation,
    app_server_process_options,
    install_parent_termination_handler,
)
from vega.execution_control import RunnerExecutionContext
from vega.project_config import CodexExecOptions
from vega.provider_session import (
    PendingSteer,
    ensure_session_handle,
    load_provider_sessions,
    mutate_provider_sessions,
    queue_steer,
    set_session_owner,
    summarize_provider_interaction,
)
from vega.review_contract import ReviewVerdict


def test_command_approval_summary_hides_unknown_action_label() -> None:
    summary = summarize_provider_interaction(
        "item/commandExecution/requestApproval",
        {
            "commandActions": [
                {"type": "unknown", "command": "opaque"},
            ],
            "reason": "需要删除生成缓存",
        },
    )

    assert summary == (
        "未分类命令执行（请接管原生会话确认）；需要删除生成缓存"
    )


@pytest.mark.parametrize(
    ("mode", "sandbox", "approval", "reviewer"),
    [("ask", "workspace-write", "on-request", "user"),
     ("auto-review", "workspace-write", "on-request", "auto_review"),
     ("full-access", "danger-full-access", "never", "user")],
)
def test_app_server_reuses_thread_and_injects_pending_anchor(
    tmp_path: Path,
    mode: str, sandbox: str, approval: str, reviewer: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_fake_app_server(repo)
    run_dir = tmp_path / "runs" / "agent-run"
    run_dir.mkdir(parents=True)
    _write_task_anchor_inputs(run_dir)
    events: list[str] = []
    runner = _runner(run_dir)
    mutate_provider_sessions(
        run_dir, "agent.session",
        lambda state: setattr(state, "worker_permission_mode", mode),
    )

    first = runner.run(
        "第一轮 EARLY_COMPLETE",
        repo,
        sandbox="read-only",
        timeout_seconds=30,
        execution_context=_execution_context(
            run_dir,
            "first",
            events,
        ),
    )
    assert first.status == "success"
    first_args = json.loads(
        (repo / ".fake-app-server-state.json").read_text(encoding="utf-8")
    )["server_args"]
    assert first_args == [
        "--listen", "stdio://", "--disable", "multi_agent", "--disable", "multi_agent_v2",
    ]
    first_state = load_provider_sessions(run_dir)
    assert "VEGA_CHECK_V1" not in json.loads((repo / ".fake-app-server-state.json").read_text(encoding="utf-8"))["prompts"][0]
    assert first_state.handles["worker"].thread_id == "thread-1"
    assert first_state.handles["worker"].compaction_pending is True
    assert first_state.handles["worker"].total_tokens == 42

    queue_steer(run_dir, "worker", "补充检查边界条件")
    second = runner.run(
        "第二轮",
        repo,
        sandbox="workspace-write",
        timeout_seconds=30,
        execution_context=_execution_context(
            run_dir,
            "second",
            events,
        ),
    )

    assert second.status == "success"
    fake_state = json.loads(
        (repo / ".fake-app-server-state.json").read_text(encoding="utf-8")
    )
    assert fake_state["starts"] == 1
    assert fake_state["resumes"] == 1
    assert fake_state["thread_start_params"]["model"] == "fake-model"
    assert fake_state["thread_start_params"]["approvalPolicy"] == "never"
    assert fake_state["turn_start_params"][0]["effort"] == "high"
    assert fake_state["resume_params"][0]["sandbox"] == sandbox
    assert fake_state["resume_params"][0]["approvalPolicy"] == approval
    assert fake_state["resume_params"][0]["approvalsReviewer"] == reviewer
    assert fake_state["server_args"] == first_args
    opt_out = fake_state["initialize_params"]["capabilities"][
        "optOutNotificationMethods"
    ]
    assert "item/agentMessage/delta" in opt_out
    assert "item/completed" not in opt_out
    assert "Vega Task Anchor" in fake_state["prompts"][1]
    assert "补充检查边界条件" in fake_state["prompts"][1]
    assert any(event.endswith("thread_ready") for event in events)
    assert any(event.endswith("context_compacted") for event in events)
    current = load_provider_sessions(run_dir).handles["worker"]
    assert current.sandbox == sandbox
    assert current.approval_policy == approval
    assert current.permissions_verified is True
    profile_runner = CodexAppServerRunner(
        run_dir,
        "worker",
        work_item_id="WI-01",
        contract_revision=1,
        plan_revision=1,
        options=CodexExecOptions(profile="vega-test"),
    )
    assert profile_runner._global_args() == ["--profile", "vega-test"]


def test_worker_transfers_only_selected_assertions(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_fake_app_server(repo)
    (repo / "module.py").write_text("def read(x): return 0")
    (repo / ".gitignore").write_text(".fake-app-server-state.json\n")
    for args in (["init"], ["add", "."], ["-c", "user.name=Test", "-c",
                 "user.email=test@example.invalid", "commit", "-m", "准备"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    run_dir = tmp_path / "runs" / "worker"
    run_dir.mkdir(parents=True)
    context = _execution_context(run_dir, "checks", [])
    runner = _runner(run_dir)
    from vega.agent_contract_support import canonical_digest
    runner.acceptance_count = 1
    runner.symbol_digests = (canonical_digest({"symbol": "read"}),)
    result = runner.run(
        "CHECK_ASSERTIONS", repo, sandbox="workspace-write",
        timeout_seconds=30, execution_context=context,
    )
    assert result.status == "success"
    assert "VEGA_CHECK_V1" in json.loads((repo / ".fake-app-server-state.json").read_text(encoding="utf-8"))["prompts"][0]
    assert result.worker_checks is not None
    assert result.worker_checks.mentions == runner.symbol_digests
    assert result.worker_checks.cases == ("1:boundary:Eq:int",)
    assert result.worker_checks.operation_id == context.execution_id
    assert "PRIVATE_LITERAL" not in repr(result)


def test_app_server_wraps_windows_batch_launcher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = tmp_path / "codex.CMD"
    launcher.write_text("@echo off\n", encoding="utf-8")
    command_shell = tmp_path / "cmd.exe"
    monkeypatch.setenv("COMSPEC", str(command_shell))
    invocation = AppServerInvocation(
        executable=str(launcher),
        run_dir=str(tmp_path / "run"),
        role_key="worker",
        repo_path=str(tmp_path / "repo"),
        sandbox="workspace-write",
    )

    command = _app_server_command(invocation, windows=True)

    assert isinstance(command, list)
    assert command[:5] == [
        str(command_shell),
        "/d",
        "/v:off",
        "/s",
        "/c",
    ]
    assert str(launcher) in command[5]
    assert "app-server" in command[5]
    assert app_server_process_options(windows=True) == {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)
    }
    assert app_server_process_options(windows=False) == {
        "start_new_session": True
    }


def test_posix_helper_installs_controlled_termination_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed: dict[int, object] = {}
    monkeypatch.setattr(
        signal,
        "signal",
        lambda signum, handler: installed.__setitem__(signum, handler),
    )

    install_parent_termination_handler(windows=False)

    handler = installed[signal.SIGTERM]
    with pytest.raises(SystemExit, match=str(128 + signal.SIGTERM)):
        handler(signal.SIGTERM, None)


def test_posix_root_probe_explicitly_uses_posix_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        codex_app_server_process,
        "is_process_alive",
        lambda process_id, *, windows: observed.append((process_id, windows))
        or False,
    )

    assert codex_app_server_process._posix_root_process_alive(42) is False
    assert observed == [(42, False)]


def test_posix_shutdown_checks_process_group_after_root_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = SimpleNamespace(pid=42, poll=lambda: 0)
    monkeypatch.setattr(
        codex_app_server_process,
        "_posix_process_group_alive",
        lambda process_group_id: process_group_id == 42,
    )
    observed: list[int] = []

    def terminate(current, *_args):
        observed.append(current.pid)
        return codex_app_server_process.ProcessTerminationResult(True, "done")

    monkeypatch.setattr(
        codex_app_server_process,
        "terminate_posix_process",
        terminate,
    )

    result = codex_app_server_process.terminate_app_server_tree(
        process,  # type: ignore[arg-type]
        windows=False,
    )

    assert result.succeeded is True
    assert observed == [42]


def test_app_server_rejects_unconfirmed_process_tree_shutdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation = AppServerInvocation(
        executable="codex",
        run_dir=str(tmp_path),
        role_key="worker",
        repo_path=str(tmp_path),
        sandbox="workspace-write",
    )
    client = _AppServerClient(invocation)
    client.process = SimpleNamespace(stdin=None)
    emitted: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        "vega.codex_app_server.terminate_app_server_tree",
        lambda *_args, **_kwargs: codex_app_server_process.ProcessTerminationResult(
            False,
            "unconfirmed",
        ),
    )
    monkeypatch.setattr(client, "_set_lifecycle", lambda *_args: None)
    monkeypatch.setattr(
        "vega.codex_app_server._emit_result",
        lambda status, **kwargs: emitted.append((status, kwargs.get("error"))),
    )

    assert client._shutdown() is False
    assert emitted == [("error", "App Server 进程树终止未确认。")]


def test_app_server_normalizes_reviewer_output_schema() -> None:
    original = ReviewVerdict.model_json_schema()

    normalized = _strict_output_schema(original)

    assert isinstance(normalized, dict)
    assert normalized["required"] == list(normalized["properties"])
    finding = normalized["$defs"]["ReviewFinding"]
    assert finding["required"] == list(finding["properties"])
    assert original["required"] == ["summary"]


def test_app_server_rejects_unverified_read_only_permission() -> None:
    with pytest.raises(RuntimeError, match="实际 sandbox 与请求不一致"):
        require_thread_permissions(
            {
                "sandbox": {"type": "workspaceWrite"},
                "approvalPolicy": "never",
            },
            requested_sandbox="read-only",
        )


@pytest.mark.parametrize("drift", ["response", "stored", "revision", "policy"])
def test_resume_preserves_original_binding(tmp_path, monkeypatch, drift):
    runner = _runner(tmp_path)
    runner._prepare_handle()
    mutate_provider_sessions(
        tmp_path, "agent.session", lambda state: setattr(state.handles["worker"], "thread_id", "original"),
    )
    client = _AppServerClient(AppServerInvocation(
        executable="codex", run_dir=str(tmp_path), role_key="worker",
        repo_path=str(tmp_path), sandbox="read-only",
    ))

    def resume(method, params, **kwargs):
        assert method == "thread/resume" and params["threadId"] == "original"
        if drift == "policy":
            mutate_provider_sessions(
                tmp_path, "agent.session", lambda state: setattr(state, "worker_permission_mode", "full-access"),
            )
        elif drift != "response":
            field, value = ("thread_id", "replacement") if drift == "stored" else ("plan_revision", 2)
            mutate_provider_sessions(
                tmp_path, "agent.session", lambda state: setattr(state.handles["worker"], field, value),
            )
        return {
            "thread": {"id": "foreign" if drift == "response" else "original"},
            "cwd": str(tmp_path), "sandbox": {"type": "readOnly", "networkAccess": False},
            "approvalPolicy": "never", "approvalsReviewer": "user",
        }

    monkeypatch.setattr(client.rpc, "request", resume)
    with pytest.raises(RuntimeError, match="Thread"):
        client._open_thread()
    handle = load_provider_sessions(tmp_path).handles["worker"]
    assert handle.thread_id == ("replacement" if drift == "stored" else "original")
    assert handle.plan_revision == (2 if drift == "revision" else 1)
    assert not handle.permissions_verified
    assert client.thread_id is None


@pytest.mark.parametrize(
    "override",
    [{"approvalPolicy": "never"}, {"approvalsReviewer": None},
     {"sandbox": {"type": "dangerFullAccess"}}, {"cwd": "different-root"},
     {"sandbox": {"type": "workspaceWrite", "writableRoots": ["outside"],
                  "networkAccess": False, "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}}],
)
def test_app_server_rejects_changed_permissions_on_resume(tmp_path: Path, override: dict) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_fake_app_server(repo)
    run_dir = tmp_path / "runs" / "agent-run"
    run_dir.mkdir(parents=True)
    runner = _runner(run_dir)
    first = runner.run(
        "首次实现", repo, sandbox="workspace-write", timeout_seconds=30,
        execution_context=_execution_context(run_dir, "initial", []),
    )
    assert first.status == "success"
    (repo / ".fake-permission-override.json").write_text(json.dumps(override), encoding="utf-8")
    resumed = runner.run(
        "不应送入模型", repo, sandbox="workspace-write", timeout_seconds=30,
        execution_context=_execution_context(run_dir, "changed", []),
    )
    assert resumed.status == "error"
    assert not load_provider_sessions(run_dir).handles["worker"].permissions_verified
    observed = json.loads((repo / ".fake-app-server-state.json").read_text(encoding="utf-8"))
    assert len(observed["prompts"]) == 1


@pytest.mark.parametrize("role", ["worker", "reviewer:WI-01"])
def test_app_server_read_only_roles_do_not_inherit_worker_full_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_fake_app_server(repo)
    run_dir = tmp_path / "runs" / "agent-run"
    run_dir.mkdir(parents=True)
    runner = _runner(run_dir)
    runner.role_key = role
    runner.isolate_session = True
    monkeypatch.setattr(
        "vega.codex_app_server_runner.build_mcp_disable_overrides", lambda *a, **kw: [],
    )
    mutate_provider_sessions(
        run_dir, "agent.session", lambda state: setattr(state, "worker_permission_mode", "full-access"),
    )
    result = runner.run(
        "只读调查", repo, sandbox="read-only", timeout_seconds=30,
        execution_context=_execution_context(run_dir, "readonly", []),
    )
    assert result.status == "success"
    handle = load_provider_sessions(run_dir).handles[role]
    assert handle.sandbox == "read-only" and handle.approval_policy == "never"
    assert handle.permissions_verified
    rejected = runner.run(
        "不能写入", repo, sandbox="workspace-write", timeout_seconds=30,
        execution_context=_execution_context(run_dir, "reject-write", []),
    )
    assert rejected.status == "error"
    observed = json.loads((repo / ".fake-app-server-state.json").read_text(encoding="utf-8"))
    assert len(observed["prompts"]) == 1
    assert observed["thread_start_params"]["approvalsReviewer"] == "user"
    assert observed["server_args"] == [
        "--listen", "stdio://", "--disable", "hooks", "--disable", "memories", "--disable", "plugins",
    ]


@pytest.mark.parametrize(("prompt", "decision"), [
    ("ASK_APPROVAL", "accept"), ("ASK_APPROVAL", "decline"), ("ASK_FILE_APPROVAL", "accept"),
])
def test_app_server_waits_for_explicit_approval_response(
    tmp_path: Path,
    prompt: str,
    decision: str,
) -> None:
    from vega.agent_cli_interaction import ProviderInteractionPump, TerminalApprovalPrompt

    class LocalPrompt(TerminalApprovalPrompt):
        def poll_approval(self, interaction, context):
            self.context = context
            return decision

    repo = tmp_path / "repo"
    repo.mkdir()
    _write_fake_app_server(repo)
    run_dir = tmp_path / "runs" / "agent-run"
    run_dir.mkdir(parents=True)
    runner = _runner(run_dir)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            runner.run,
            prompt,
            repo,
            sandbox="workspace-write",
            timeout_seconds=30,
            execution_context=_execution_context(run_dir, "approval", []),
        )
        interaction_id = _wait_for_interaction(run_dir)
        terminal = LocalPrompt(lambda update: None)
        pump = ProviderInteractionPump(run_dir, prompt=terminal)
        assert pump.poll().status == "waiting"
        deadline = time.monotonic() + 20
        while True:
            remaining = deadline - time.monotonic()
            assert remaining > 0, "App Server 未消费明确响应"
            try:
                result = future.result(timeout=min(0.05, remaining))
                break
            except TimeoutError:
                # 与 CLI 一样继续轮询；锁忙后必须重新确认，不能仅等 Provider 超时。
                assert pump.poll().status in {"waiting", "idle"}

    assert result.status == "success"
    state = load_provider_sessions(run_dir)
    interaction = next(
        item
        for item in state.interactions
        if item.interaction_id == interaction_id
    )
    assert interaction.status == "closed"
    fake_state = json.loads(
        (repo / ".fake-app-server-state.json").read_text(encoding="utf-8")
    )
    assert fake_state["approval_response"] == {"decision": decision}
    assert fake_state["approval_response_count"] == 1
    assert terminal.context["binding"]["interaction_id"] == interaction_id
    assert "DO_NOT_PERSIST_APPROVAL" in json.dumps(terminal.context)
    assert not list((run_dir / ".provider-approvals").glob("*.json"))
    for path in run_dir.rglob("*"):
        if path.is_file():
            assert b"DO_NOT_PERSIST_APPROVAL" not in path.read_bytes(), path.name


def test_app_server_closes_natively_resolved_request_without_response(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_fake_app_server(repo)
    run_dir = tmp_path / "runs" / "agent-run"
    run_dir.mkdir(parents=True)
    result = _runner(run_dir).run(
        "ASK_APPROVAL RESOLVE_REQUEST", repo, sandbox="workspace-write", timeout_seconds=30,
        execution_context=_execution_context(run_dir, "resolved", []),
    )
    assert result.status == "success"
    interaction = load_provider_sessions(run_dir).interactions[0]
    assert interaction.status == "closed" and interaction.response is None
    state = json.loads((repo / ".fake-app-server-state.json").read_text(encoding="utf-8"))
    assert state.get("approval_response_count", 0) == 0
    assert not list((run_dir / ".provider-approvals").glob("*.json"))


def test_app_server_preserves_safe_turn_error(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_fake_app_server(repo)
    run_dir = tmp_path / "runs" / "agent-run"
    run_dir.mkdir(parents=True)

    result = _runner(run_dir).run(
        "FAIL_TURN",
        repo,
        sandbox="workspace-write",
        timeout_seconds=30,
        execution_context=_execution_context(run_dir, "failure", []),
    )

    assert result.status == "error"
    assert result.error is not None
    assert "fake turn failed" in result.error


def test_app_server_ignores_unknown_event_flood(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_fake_app_server(repo)
    run_dir = tmp_path / "runs" / "agent-run"
    run_dir.mkdir(parents=True)

    result = _runner(run_dir).run(
        "UNKNOWN_EVENT_FLOOD",
        repo,
        sandbox="workspace-write",
        timeout_seconds=30,
        execution_context=_execution_context(run_dir, "unknown-events", []),
    )

    assert result.status == "success"
    assert "fake worker 完成" in result.output


def test_app_server_retries_overload_with_fixed_budget(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_fake_app_server(repo)
    run_dir = tmp_path / "runs" / "agent-run"
    run_dir.mkdir(parents=True)

    recovered = _runner(run_dir).run(
        "OVERLOAD_THEN_SUCCESS",
        repo,
        sandbox="workspace-write",
        timeout_seconds=30,
        execution_context=_execution_context(run_dir, "overload-recovered", []),
    )
    exhausted = _runner(run_dir).run(
        "OVERLOAD_ALWAYS",
        repo,
        sandbox="workspace-write",
        timeout_seconds=30,
        execution_context=_execution_context(run_dir, "overload-exhausted", []),
    )

    assert recovered.status == "success"
    fake_state = json.loads(
        (repo / ".fake-app-server-state.json").read_text(encoding="utf-8")
    )
    assert fake_state["recoverable_overloads"] == 2
    assert fake_state["exhausted_overloads"] == 4
    assert exhausted.status == "error"
    assert exhausted.error is not None
    assert "-32001" in exhausted.error


def test_app_server_does_not_wait_for_inherited_stderr_handle(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_fake_app_server(repo)
    run_dir = tmp_path / "runs" / "agent-run"
    run_dir.mkdir(parents=True)
    started_at = time.monotonic()

    result = _runner(run_dir).run(
        "HOLD_STDERR",
        repo,
        sandbox="workspace-write",
        timeout_seconds=30,
        execution_context=_execution_context(run_dir, "stderr-handle", []),
    )

    assert result.status == "success"
    assert time.monotonic() - started_at < 6


def test_provider_session_resets_on_contract_revision_and_has_one_owner(
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "runs" / "agent-run"
    run_dir.mkdir(parents=True)

    def first(state) -> None:
        handle = ensure_session_handle(
            state,
            "worker",
            work_item_id="WI-01",
            contract_revision=1,
            plan_revision=1,
        )
        handle.thread_id = "thread-old"
        handle.lifecycle = "idle"

    mutate_provider_sessions(run_dir, "agent.session", first)
    set_session_owner(run_dir, "worker", "human")
    with pytest.raises(ValueError, match="人工接管"):
        queue_steer(run_dir, "worker", "继续执行")

    def revise(state) -> None:
        ensure_session_handle(
            state,
            "worker",
            work_item_id="WI-01",
            contract_revision=2,
            plan_revision=2,
        )

    mutate_provider_sessions(run_dir, "agent.session", revise)
    handle = load_provider_sessions(run_dir).handles["worker"]
    assert handle.thread_id is None
    assert handle.lifecycle == "new"
    assert handle.owner == "human"

    def reviewer(state) -> None:
        handle = ensure_session_handle(
            state,
            "reviewer:WI-01",
            work_item_id="WI-01",
            contract_revision=2,
            plan_revision=1,
        )
        handle.thread_id = "review-thread-old"
        handle.turn_count = 2

    mutate_provider_sessions(run_dir, "agent.session", reviewer)

    def replan(state) -> None:
        ensure_session_handle(
            state,
            "reviewer:WI-01",
            work_item_id="WI-01",
            contract_revision=2,
            plan_revision=2,
        )

    mutate_provider_sessions(run_dir, "agent.session", replan)
    reviewer_handle = load_provider_sessions(run_dir).handles["reviewer:WI-01"]
    assert reviewer_handle.thread_id is None
    assert reviewer_handle.turn_count == 0
    assert reviewer_handle.last_event == "review_plan_revision_changed"


def test_provider_session_history_keeps_pending_items(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "agent-run"
    run_dir.mkdir(parents=True)

    def fill(state) -> None:
        handle = ensure_session_handle(
            state,
            "worker",
            work_item_id="WI-01",
            contract_revision=1,
            plan_revision=1,
        )
        handle.thread_id = "thread-1"
        for index in range(101):
            state.steers.append(
                PendingSteer(
                    steer_id=f"closed-{index}",
                    role_key="worker",
                    instruction="历史",
                    status="rejected",
                    result_note="已关闭",
                )
            )

    mutate_provider_sessions(run_dir, "agent.session", fill)
    pending = queue_steer(run_dir, "worker", "仍需发送")
    state = load_provider_sessions(run_dir)

    assert len(state.steers) == 101
    assert any(item.steer_id == pending.steer_id for item in state.steers)


def _runner(run_dir: Path) -> CodexAppServerRunner:
    def choose(state) -> None:
        state.worker_permission_mode = "ask"
        state.worker_permission_source = "explicit"
    mutate_provider_sessions(run_dir, "agent.session", choose)
    return CodexAppServerRunner(
        run_dir,
        "worker",
        work_item_id="WI-01",
        contract_revision=1,
        plan_revision=1,
        executable=sys.executable,
        options=CodexExecOptions(
            model="fake-model",
            reasoning_effort="high",
        ),
    )


def _execution_context(
    run_dir: Path,
    name: str,
    events: list[str],
) -> RunnerExecutionContext:
    execution_id = hashlib.sha256(name.encode("utf-8")).hexdigest()[:32]
    return RunnerExecutionContext(
        execution_root=run_dir,
        execution_dir=run_dir / "executions" / name,
        run_id=run_dir.name,
        step="worker",
        execution_id=execution_id,
        heartbeat_interval_seconds=0.05,
        progress_reporter=lambda event, elapsed: events.append(event),
    )


def _write_task_anchor_inputs(run_dir: Path) -> None:
    (run_dir / "agent-state.json").write_text(
        json.dumps(
            {
                "data": {
                    "run_id": run_dir.name,
                    "contract_revision": 1,
                    "execution_plan_revision": 1,
                    "current_work_item": "WI-01",
                    "phase": "acting",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (run_dir / "task-brief.md").write_text(
        "继续当前 Work Item，保持已批准合同不变。\n",
        encoding="utf-8",
    )


def _wait_for_interaction(run_dir: Path) -> str:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        state = load_provider_sessions(run_dir)
        pending = [
            item
            for item in state.interactions
            if item.status == "pending"
        ]
        if pending:
            return pending[0].interaction_id
        time.sleep(0.05)
    raise AssertionError("App Server 没有发布待响应请求")


def _write_fake_app_server(repo: Path) -> None:
    script = r'''
import json
import subprocess
import sys
from pathlib import Path

state_path = Path(__file__).with_name(".fake-app-server-state.json")
state = (
    json.loads(state_path.read_text(encoding="utf-8"))
    if state_path.exists()
    else {"starts": 0, "resumes": 0, "prompts": []}
)
state["server_args"] = sys.argv[1:]
thread_id = "thread-1"
turn_id = None

def save():
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

def send(payload):
    print(json.dumps(payload, ensure_ascii=False), flush=True)

def thread_result(params):
    sandbox_types = {
        "read-only": "readOnly",
        "workspace-write": "workspaceWrite",
        "danger-full-access": "dangerFullAccess",
    }
    sandbox = {"type": sandbox_types[params["sandbox"]]}
    if params["sandbox"] != "danger-full-access":
        sandbox["networkAccess"] = False
    if params["sandbox"] == "workspace-write":
        sandbox.update(writableRoots=[], excludeTmpdirEnvVar=True, excludeSlashTmp=True)
    result = {
        "thread": {"id": thread_id},
        "cwd": params["cwd"],
        "sandbox": sandbox,
        "approvalPolicy": params.get("approvalPolicy", "on-request"),
        "approvalsReviewer": params["approvalsReviewer"],
    }
    override_path = Path(__file__).with_name(".fake-permission-override.json")
    if override_path.exists():
        result.update(json.loads(override_path.read_text(encoding="utf-8")))
    return result

def complete():
    message = json.dumps({
        "claimed_status": "completed",
        "summary": "fake worker 完成",
        "tests_claimed": [],
        "remaining_questions": [],
    }, ensure_ascii=False)
    send({"method": "item/started", "params": {
        "item": {"type": "commandExecution"}}})
    send({"method": "item/completed", "params": {
        "item": {"type": "commandExecution"}}})
    if "CHECK_ASSERTIONS" in prompt:
        Path("module.py").write_text("def read(x): return 1")
        item = {"type": "commandExecution", "source": "agent", "status": "inProgress", "id": "check-1", "cwd": str(Path.cwd()),
                "command": """python3 -B - <<'PY'
from module import read
assert read("PRIVATE_LITERAL") == 1, "1:boundary"
print("VEGA_CHECK_V1", __debug__)
PY"""}
        params = {"threadId": thread_id, "turnId": turn_id, "item": item}
        send({"method": "item/started", "params": params})
        item.update(status="completed", exitCode=0, aggregatedOutput="VEGA_CHECK_V1 True\n")
        send({"method": "item/completed", "params": params})
    send({"method": "thread/tokenUsage/updated", "params": {
        "tokenUsage": {
            "total": {"totalTokens": 42, "cachedInputTokens": 21},
            "modelContextWindow": 1000,
        }}})
    send({"method": "thread/compacted", "params": {"threadId": thread_id}})
    send({"method": "item/completed", "params": {
        "threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "text": message}}})
    send({"method": "turn/completed", "params": {
        "threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}})

def fail():
    send({"method": "error", "params": {
        "error": {
            "message": "fake turn failed",
            "additionalDetails": None,
            "codexErrorInfo": "badRequest",
        },
        "threadId": thread_id,
        "turnId": turn_id,
        "willRetry": False,
    }})
    send({"method": "turn/completed", "params": {
        "turn": {"id": turn_id, "status": "failed"}}})

for raw in sys.stdin:
    request = json.loads(raw)
    method = request.get("method")
    if method == "initialize":
        state["initialize_params"] = request["params"]
        save()
        send({"id": request["id"], "result": {}})
    elif method == "initialized":
        pass
    elif method == "thread/start":
        state["starts"] += 1
        state["thread_start_params"] = request["params"]
        save()
        send({"method": "thread/started", "params": {"thread": {"id": thread_id}}})
        send({"id": request["id"], "result": thread_result(request["params"])})
    elif method == "thread/resume":
        state["resumes"] += 1
        state.setdefault("resume_params", []).append(request["params"])
        save()
        send({"id": request["id"], "result": thread_result(request["params"])})
    elif method == "turn/start":
        prompt = request["params"]["input"][0]["text"]
        if "OVERLOAD_THEN_SUCCESS" in prompt:
            count = state.get("recoverable_overloads", 0)
            if count < 2:
                state["recoverable_overloads"] = count + 1
                save()
                send({"id": request["id"], "error": {
                    "code": -32001,
                    "message": "Server overloaded",
                }})
                continue
        if "OVERLOAD_ALWAYS" in prompt:
            state["exhausted_overloads"] = state.get("exhausted_overloads", 0) + 1
            save()
            send({"id": request["id"], "error": {
                "code": -32001,
                "message": "Server overloaded",
            }})
            continue
        turn_id = f"turn-{len(state['prompts']) + 1}"
        state["prompts"].append(prompt)
        state.setdefault("turn_start_params", []).append(request["params"])
        save()
        if "UNKNOWN_EVENT_FLOOD" in prompt:
            for index in range(600):
                send({"method": "future/event", "params": {"index": index}})
        if "HOLD_STDERR" in prompt:
            subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                stdout=subprocess.DEVNULL,
            )
        send({"method": "turn/started", "params": {"turn": {"id": turn_id}}})
        if "EARLY_COMPLETE" in prompt:
            complete()
            send({"id": request["id"], "result": {"turn": {"id": turn_id}}})
        else:
            send({"id": request["id"], "result": {"turn": {"id": turn_id}}})
        if "FAIL_TURN" in prompt:
            fail()
        elif "ASK_FILE_APPROVAL" in prompt:
            send({"method": "item/started", "params": {
                "threadId": thread_id, "turnId": turn_id,
                "item": {"id": "file-1", "type": "fileChange", "changes": [{
                    "path": "example.txt", "kind": {"type": "add"},
                    "diff": "+DO_NOT_PERSIST_APPROVAL",
                }]},
            }})
            send({"id": "99", "method": "item/fileChange/requestApproval", "params": {
                "threadId": thread_id, "turnId": turn_id, "itemId": "file-1", "startedAtMs": 0,
            }})
        elif "ASK_APPROVAL" in prompt:
            send({
                "id": "99",
                "method": "item/commandExecution/requestApproval",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "itemId": "command-1",
                    "startedAtMs": 0,
                    "command": "echo DO_NOT_PERSIST_APPROVAL",
                    "cwd": str(Path.cwd()),
                    "commandActions": [{"type": "read"}],
                    "reason": "测试审批 DO_NOT_PERSIST_APPROVAL",
                },
            })
            if "RESOLVE_REQUEST" in prompt:
                send({"method": "serverRequest/resolved", "params": {
                    "threadId": thread_id, "requestId": "99",
                }})
                complete()
        elif "EARLY_COMPLETE" not in prompt:
            complete()
    elif request.get("id") == "99":
        state["approval_response"] = request["result"]
        state["approval_response_count"] = state.get("approval_response_count", 0) + 1
        save()
        complete()
    elif method == "turn/steer":
        state.setdefault("steers", []).append(
            request["params"]["input"][0]["text"]
        )
        save()
        send({"id": request["id"], "result": {}})
'''
    (repo / "app-server").write_text(
        script.lstrip(),
        encoding="utf-8",
        newline="\n",
    )
