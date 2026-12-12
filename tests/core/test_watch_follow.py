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
