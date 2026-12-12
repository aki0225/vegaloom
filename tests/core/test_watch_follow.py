from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vega import cli


@pytest.mark.parametrize("replacement_count", [1, 3])
@pytest.mark.parametrize("json_output", [False, True])
def test_watch_follow_child_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement_count: int,
    json_output: bool,
) -> None:
    """真实读取安全进度文件，仅以确定性快照替代运行状态和等待。"""
    monkeypatch.chdir(tmp_path)
    parent = "20261104-120000-parent"
    children = ["20261104-120001-child-a", "20261104-120002-child-b"]
    for run_id in [parent, *children]:
        (tmp_path / "runs" / run_id).mkdir(parents=True)
    trace = tmp_path / "runs" / parent / "trace.jsonl"
    trace.write_text(json.dumps({
        "event": "change_run_started", "ts": "2026-11-04T12:00:00+00:00",
    }) + "\n", encoding="utf-8")
    event = {
        "version": 2, "step": "worker", "event": "command_started",
        "ts": "2026-11-04T12:00:01+00:00",
        "command": "private-command", "reasoning": "private-reasoning",
    }
    for child, count in zip(children, [3, replacement_count], strict=True):
        (tmp_path / "runs" / child / "progress.jsonl").write_text(
            (json.dumps(event) + "\n") * count, encoding="utf-8",
        )
    poll = 0

    def status(*_args):
        return {
            "kind": "agent", "status": "stopped" if poll == 5 else "running",
            "current_step": "stopped" if poll == 5 else "acting",
            "last_child_run": children[0 if poll in {0, 1, 5} else 1],
        }

    def advance(_interval):
        nonlocal poll
        poll += 1
        assert poll <= 5
        if poll == 3:
            with (tmp_path / "runs" / children[1] / "progress.jsonl").open(
                "a", encoding="utf-8",
            ) as stream:
                stream.write((json.dumps(event) + "\n") * 3)
            with trace.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({
                    "event": "change_contract_approved",
                    "ts": "2026-11-04T12:00:00+00:00",
                }) + "\n")

    monkeypatch.setattr(cli, "run_status_payload", status)
    monkeypatch.setattr(cli.time, "sleep", advance)
    args = ["watch", "--run", parent, "--follow", "--limit", "2"]
    result = CliRunner().invoke(cli.app, args + (["--json"] if json_output else []))
    assert result.exit_code == 0, result.output
    assert poll == 5
    assert "private-command" not in result.output
    assert "private-reasoning" not in result.output
    if json_output:
        snapshots = [json.loads(line) for line in result.output.splitlines()]
        assert len(snapshots) == 6
        assert snapshots[0] == snapshots[1]
        assert snapshots[3] == snapshots[4]
        assert len(snapshots[0]["progress"]) == 2
        assert len(snapshots[2]["progress"]) == 2
        assert snapshots[2]["progress"][-1]["child_run"] == children[1]
        assert snapshots[-1]["status"] == "stopped"
    else:
        assert result.output.count(f"child={children[0]}") == 2
        assert result.output.count(f"child={children[1]}") == replacement_count + 3
        assert "agent / 已启动" not in result.output
        assert result.output.count("agent / 更新执行计划") == 1
        assert result.output.splitlines()[-1] == f"run={parent} status=stopped step=stopped"


@pytest.mark.parametrize("transition", ["switch", "lost", "alias", "linked_log", "json"])
def test_watch_follow_final_child_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    parent = "20261104-120000-parent"
    first = "20261104-120001-child-a"
    second = "20261104-120002-child-b"
    runs = tmp_path / "runs"
    for run_id in (parent, first, second):
        (runs / run_id).mkdir(parents=True)
    unrelated = "20261104-120003-unrelated"
    (runs / unrelated).mkdir()
    (runs / unrelated / "progress.jsonl").write_text("invalid\n", encoding="utf-8")
    (runs / parent / "trace.jsonl").write_text(
        json.dumps({"event": "change_run_started", "child_run": unrelated}) + "\n",
        encoding="utf-8",
    )
    log = runs / first / "progress.jsonl"
    event = {"version": 2, "step": "worker", "event": "command_started"}
    log.write_text(json.dumps(event) + "\n", encoding="utf-8")
    switched = False

    def status(*_args):
        child = {"lost": None, "alias": f"runs/{second}"}.get(transition, second)
        return {
            "kind": "agent", "status": "stopped" if switched else "running",
            "current_step": "stopped" if switched else "acting",
            "last_child_run": child if switched else first,
        }

    def advance(_interval):
        nonlocal switched
        assert not switched
        switched = True
        tail = {**event, "event": "command_completed", "command": "private-command"}
        with log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(tail) + "\n")
            if transition in {"json", "lost", "alias"}:
                # 这些快照无权补读旧 child，即使日志损坏也不应触发解析。
                stream.write("invalid\n")
        if transition == "linked_log":
            moved = log.rename(tmp_path / "outside.jsonl")
            try:
                log.symlink_to(moved)
            except OSError:
                pytest.skip("当前环境不允许创建符号链接")
        (runs / second / "progress.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")

    monkeypatch.setattr(cli, "run_status_payload", status)
    monkeypatch.setattr(cli.time, "sleep", advance)
    args = ["watch", "--run", parent, "--follow", "--limit", "1"]
    if transition == "json":
        args.append("--json")
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert "private-command" not in result.output
    lines = result.output.splitlines()
    if transition == "json":
        assert [json.loads(line)["progress"][0]["child_run"] for line in lines] == [first, second]
        return
    expected = [f"- worker / 开始执行命令 / child={first}"]
    if transition == "switch":
        expected.append(f"- worker / 命令执行完成 / child={first}")
    if transition in {"switch", "linked_log"}:
        expected.append(f"- worker / 开始执行命令 / child={second}")
    assert lines[1:-1] == expected
    assert lines[-1] == f"run={parent} status=stopped step=stopped"


@pytest.mark.parametrize("case", [
    "between", "ahead", "json", "missing", "broken", "parent", "child", "operation",
    "kind", "alias", "linked", "conflict", "wrong_phase", "wrong_ref", "replay",
    "linked_trace", "conflicting_kind", "wrong_version", "retry_only",
    "no_item", "blank_item", "bool_schema", "zero_version",
])
def test_watch_follow_between_polls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    from vega.agent_operation import operation_ref
    from vega.progress import RunProgressLog

    monkeypatch.chdir(tmp_path)
    parent = "20261104-120000-parent"
    runs = tmp_path / "runs"
    run_dir = runs / parent
    (run_dir / "operations").mkdir(parents=True)
    children = [f"20261104-12000{i}-child" for i in range(1, 4)]
    first, middle, last = children
    trace = run_dir / "trace.jsonl"
    rows = []
    for i, child in enumerate(children, 1):
        (runs / child).mkdir()
        event = {
            "version": 2, "step": "worker", "event": "command_started",
            "command": "private-command", "reasoning": "private-reasoning",
            "ts": f"2026-11-04T12:00:0{i}+00:00",
        }
        (runs / child / "progress.jsonl").write_text(
            (json.dumps(event) + "\n") * (2 if child == middle else 1), encoding="utf-8",
        )
        if child == middle and case == "alias":
            child = f"runs/{child}"
        op = f"op-{i}"
        ref = operation_ref(op)
        identity = {"run_id": parent, "child_run": child, "operation_id": op}
        rows.append({
            **identity, "event": "worker_dispatch_committed", "phase": "acting",
            "state_version": i * 2, "work_item": "WI-01", "artifact_refs": [ref],
        })
        payload = {
            **identity, "authority": "agent_operation", "schema_version": 1,
            "operation_kind": "worker", "state_version": i * 2 - 1, "work_item_id": "WI-01",
        }
        path = run_dir / ref
        if case == "zero_version" and child == first:
            payload["state_version"] = 0
            rows[-1]["state_version"] = 1
        if child == middle:
            payload.update({
                "parent": {"run_id": first}, "child": {"child_run": last},
                "operation": {"operation_id": "other"}, "kind": {"operation_kind": "verification_retry"},
            }.get(case, {}))
            if case == "no_item":
                del payload["work_item_id"], rows[-1]["work_item"]
            if case == "blank_item":
                payload["work_item_id"] = rows[-1]["work_item"] = " "
            if case == "bool_schema":
                payload["schema_version"] = True
            if case == "missing":
                continue
            if case == "broken":
                path.write_text("{", encoding="utf-8")
                continue
            if case == "linked":
                try:
                    path.symlink_to(tmp_path / "outside.json")
                    path = tmp_path / "outside.json"
                except OSError:
                    pytest.skip("当前环境不允许创建符号链接")
        path.write_text(json.dumps(payload), encoding="utf-8")

    if case == "conflict":
        rows[1]["operation_id"] = rows[0]["operation_id"]
    if case == "wrong_phase":
        rows[1]["phase"] = "observing"
    if case == "wrong_ref":
        rows[1]["artifact_refs"] = rows[0]["artifact_refs"]
    if case == "replay":
        rows.insert(0, rows[1])
    if case == "wrong_version":
        rows[1]["state_version"] += 1
    if case in {"conflicting_kind", "retry_only"}:
        retry = {**rows[1], "event": "verification_retry_committed", "phase": "observing"}
        rows[1:2] = [rows[1], retry] if case == "conflicting_kind" else [retry]
    poll = 0
    original = RunProgressLog.read

    def read(log):
        if log.path.parent.name == middle:
            assert poll == 1 and case in {"between", "ahead"}
        return original(log)

    def status(*_args):
        visible = rows if poll or case == "ahead" else rows[:1]
        trace.write_text("".join(json.dumps(row) + "\n" for row in visible), encoding="utf-8")
        if poll and case == "linked_trace":
            try:
                trace.symlink_to(trace.rename(tmp_path / "outside.jsonl"))
            except OSError:
                pytest.skip("当前环境不允许创建符号链接")
        return {
            "kind": "agent", "status": "stopped" if poll else "running",
            "current_step": "stopped" if poll else "acting",
            "last_child_run": last if poll else first,
        }

    def advance(_interval):
        nonlocal poll
        poll += 1
        assert poll == 1

    monkeypatch.setattr(RunProgressLog, "read", read)
    monkeypatch.setattr(cli, "run_status_payload", status)
    monkeypatch.setattr(cli.time, "sleep", advance)
    args = ["watch", "--run", parent, "--follow", "--limit", "1"]
    result = CliRunner().invoke(cli.app, args + (["--json"] if case == "json" else []))
    assert result.exit_code == 0, result.exception
    assert "private-" not in result.output
    if case == "json":
        assert [json.loads(line)["progress"][0]["child_run"] for line in result.output.splitlines()] == [first, last]
    else:
        seen = [line.split("child=")[-1] for line in result.output.splitlines() if "开始执行命令" in line]
        assert seen == ([first, middle, middle, last] if case in {"between", "ahead"} else [first, last])


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("scenario", ["transition", "awaiting_approval", "ready"])
def test_watch_follow_confirms_agent_pause(tmp_path, monkeypatch, scenario, json_output):
    from types import SimpleNamespace

    monkeypatch.chdir(tmp_path)
    run = "20261104-120000-parent"
    run_dir = tmp_path / "runs" / run
    run_dir.mkdir(parents=True)
    trace = run_dir / "trace.jsonl"
    trace.write_text('{"event":"change_run_started"}\n', encoding="utf-8")
    now = 0.0
    observed = []

    def status(*_args):
        if scenario != "transition":
            state = ("paused", scenario)
        elif now < 0.2:
            state = ("created", "planning")
        elif now < 0.78:
            state = ("paused", "awaiting_approval")
        elif now < 1.61:
            state = ("paused", "ready")
        elif now < 2:
            state = ("running", "acting")
            if observed[-1] != state:
                with trace.open("a", encoding="utf-8") as stream:
                    stream.write('{"event":"change_contract_approved"}\n')
        else:
            state = ("success", "completed")
        observed.append(state)
        return {"kind": "agent", "status": state[0], "current_step": state[1]}

    def advance(delay):
        nonlocal now
        assert 0 < delay <= 0.5 and now < 2.5
        now += delay

    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    monkeypatch.setattr(cli, "run_status_payload", status)
    interval = "0.2" if scenario == "transition" else "30"
    args = ["watch", "--run", run, "--follow", "--interval", interval]
    result = CliRunner().invoke(cli.app, args + (["--json"] if json_output else []))
    assert result.exit_code == 0, result.exception
    if scenario == "transition":
        assert list(dict.fromkeys(observed)) == [
            ("created", "planning"), ("paused", "awaiting_approval"),
            ("paused", "ready"), ("running", "acting"), ("success", "completed"),
        ]
    else:
        assert 1.9 <= now <= 2.1
    lines = result.output.splitlines()
    if json_output:
        snapshots = [json.loads(line) for line in lines]
        assert [(s["status"], s["current_step"]) for s in snapshots] == observed
    else:
        assert result.output.count("agent / 已启动") == 1
        assert result.output.count("agent / 更新执行计划") == int(scenario == "transition")
        assert lines[-1] == f"run={run} status={observed[-1][0]} step={observed[-1][1]}"


@pytest.mark.parametrize(("kind", "status", "step", "follow"), [
    ("agent", "paused", "ready", False),
    ("loop", "paused", "ready", True),
    ("agent", "paused", "paused", True),
    ("agent", "needs_human", "ready", True),
    ("agent", "failed", "awaiting_approval", True),
    ("agent", "stopped", "stopped", True),
    ("agent", "success", "completed", True),
])
def test_watch_returns_immediately(tmp_path, monkeypatch, kind, status, step, follow):
    monkeypatch.chdir(tmp_path)
    run = "20261104-120000-parent"
    run_dir = tmp_path / "runs" / run
    run_dir.mkdir(parents=True)
    (run_dir / "trace.jsonl").touch()
    monkeypatch.setattr(cli, "run_status_payload", lambda *_: {
        "kind": kind, "status": status, "current_step": step,
    })
    monkeypatch.setattr(cli.time, "sleep", lambda _: pytest.fail("不应等待确认"))
    result = CliRunner().invoke(cli.app, ["watch", "--run", run] + (["--follow"] if follow else []))
    assert result.exit_code == 0, result.exception
    assert f"status={status} step={step}" in result.output
