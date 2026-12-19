from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from vega.reflect_runtime import ReflectRuntime
from vega.review_contract import ReviewVerdict
from vega.review_queue import _write_task_result
from vega.review_queue_contract import ReviewQueueItem
from vega.review_runtime import ReviewRuntime
from vega.run_status import render_run_status, run_status_payload
from vega.runner import RunnerResult


@pytest.mark.parametrize(
    ("other", "complete", "expected"),
    [
        ("acceptance_missing", True, "acceptance_missing"),
        ("approve", True, "acceptance_missing"),
        ("human_decision", True, None),
        ("legacy", True, None),
        ("request_changes", True, None),
        ("acceptance_missing", False, None),
    ],
)
def test_queue_preserves_only_complete_acceptance_blockers(other, complete, expected) -> None:
    from vega.review_queue import _complete_item, _finish_queue
    from vega.review_queue_contract import ReviewQueue, render_redacted_queue_verdict

    verdicts = []
    items = []
    for index, reason in enumerate(["acceptance_missing", other]):
        path = f"src/file_{index}.py"
        verdict = ReviewVerdict(
            verdict=reason if reason in {"approve", "request_changes"} else "needs_human",
            needs_human_reason=reason if reason in {"acceptance_missing", "human_decision"} else None,
            summary="队列审查结果", reviewed_files=[path] if complete or index == 0 else [],
            checked_items=["文件覆盖"],
        )
        # 使用既有保存格式往返，原因不依赖 ReviewQueueItem 的额外字段。
        verdict = ReviewVerdict.model_validate_json(render_redacted_queue_verdict(verdict))
        verdicts.append(verdict)
        items.append(_complete_item(
            ReviewQueueItem(item_id=f"RQ-{index}", target_files=[path], artifact_dir=f"rq-{index}"),
            RunnerResult(status="success", output="", command=["fake-reviewer"]),
            verdict, trusted=True,
        ))
    queue = ReviewQueue(
        source_run="reflect-fixture", candidate_sha="a" * 40, workspace_fingerprint="b" * 64,
        trigger=["diff_budget"], status="running", max_items=2,
        max_prompt_chars=10000, max_diff_chars=1000, items=items,
    )
    finished, aggregate = _finish_queue(queue, verdicts)
    assert aggregate.verdict == "needs_human"
    assert aggregate.needs_human_reason == expected
    assert finished.status == ("completed" if complete else "blocked")


class QueueReviewer:
    def __init__(
        self,
        *,
        fail_on_call: int | None = None,
        workspace: Path | None = None,
    ) -> None:
        self.fail_on_call = fail_on_call
        self.workspace = workspace
        self.prompts: list[str] = []
        self.timeouts: list[int] = []
        self.execution_contexts: list[object] = []
        self.live_status: list[dict[str, object]] = []

    def run(
        self,
        prompt: str,
        repo_path: Path,
        *,
        sandbox: str,
        timeout_seconds: int,
        execution_context=None,
    ) -> RunnerResult:
        del repo_path
        assert sandbox == "read-only"
        self.prompts.append(prompt)
        self.timeouts.append(timeout_seconds)
        self.execution_contexts.append(execution_context)
        if self.workspace is not None:
            self.live_status.append(
                run_status_payload(
                    self.workspace,
                    execution_context.execution_root.name,
                )
            )
        if self.fail_on_call == len(self.prompts):
            return RunnerResult(
                status="timed_out",
                output="",
                error="模拟 Reviewer 超时",
                command=["queue-reviewer"],
            )
        reviewed_files = _target_files(prompt)
        findings = []
        if len(self.prompts) == 1:
            findings.append(
                {
                    "severity": "minor",
                    "file": reviewed_files[0],
                    "line": 1,
                    "title": "保留队列 Finding",
                    "evidence": "第一项审查返回的结构化 finding。",
                    "recommendation": "最终汇总时保留。",
                }
            )
        return RunnerResult(
            status="success",
            output=json.dumps(
                {
                    "verdict": "approve",
                    "summary": "当前队列任务已检查。",
                    "findings": findings,
                    "risk_disclosures": [],
                    "reviewed_files": reviewed_files,
                    "checked_items": ["当前任务文件覆盖"],
                    "change_impacts": [{
                        "summary": "保留各批次功能影响",
                        "locations": [{"file": reviewed_files[0], "line": 1}],
                    }],
                },
                ensure_ascii=False,
            ),
            command=["queue-reviewer"],
        )


def test_review_queue_splits_over_budget_diff_and_aggregates_coverage(
    tmp_path: Path,
) -> None:
    repo = _review_repo(tmp_path / "repo", file_count=3, diff_budget=1000)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reflect_run = ReflectRuntime(workspace).run(repo)
    reviewer = QueueReviewer(workspace=workspace)

    review_run = ReviewRuntime(workspace, runner=reviewer, timeout_seconds=137).run(
        repo,
        reflect_run.name,
    )

    queue = _read_json(review_run / "review-queue.json")
    state = _read_json(review_run / "state.json")
    verdict = _read_json(review_run / "review-verdict.json")
    context = _read_json(review_run / "review-context.json")
    progress = _read_jsonl(review_run / "progress.jsonl")

    assert len(reviewer.prompts) >= 2
    assert reviewer.timeouts == [137] * len(reviewer.prompts)
    assert all("本次审查时限 137 秒" in prompt for prompt in reviewer.prompts)
    assert all("触发条件、实得与预期" in prompt for prompt in reviewer.prompts)
    assert all("缺必要实测不得 approve" in prompt for prompt in reviewer.prompts)
    assert all("实际收集" in prompt and "削弱" in prompt for prompt in reviewer.prompts)
    assert all("可观察预期" in prompt for prompt in reviewer.prompts)
    assert all("worker 的完整聊天记录" in prompt for prompt in reviewer.prompts)
    assert len(
        {
            str(execution.execution_dir)
            for execution in reviewer.execution_contexts
        }
    ) == len(reviewer.execution_contexts)
    assert reviewer.live_status[0]["review_queue_status"] == "running"
    assert reviewer.live_status[0]["review_queue_completed"] == 0
    assert reviewer.live_status[0]["review_queue_total"] >= 2
    assert queue["status"] == "completed"
    assert queue["covered"] == ["src/file_0.py", "src/file_1.py", "src/file_2.py"]
    assert queue["remaining"] == []
    assert len(queue["findings"]) == 1
    assert all(item["prompt_chars"] <= 60000 for item in queue["items"])
    assert all(item["diff_chars"] <= 1000 for item in queue["items"])
    for item, prompt in zip(queue["items"], reviewer.prompts, strict=True):
        directory = review_run / item["artifact_dir"]
        assert directory.joinpath("prompt.md").read_text(encoding="utf-8") == prompt
        assert _read_json(directory / "prompt-metrics.json")["chars"] == len(prompt)
    assert state["status"] == "success"
    assert verdict["verdict"] == "approve"
    assert verdict["reviewed_files"] == queue["covered"]
    assert len(verdict["change_impacts"]) == len(reviewer.prompts)
    assert context["truncated_sections"] == ["full_diff"]
    assert context["review_queue"]["remaining"] == []
    assert any(item["event"] == "review_queue_started" for item in progress)
    assert any(item["event"] == "review_queue_completed" for item in progress)
    assert "PASS: 完整 Diff 已由 Review Queue 分片覆盖" in (
        review_run / "eval.md"
    ).read_text(encoding="utf-8")

    payload = run_status_payload(workspace, review_run.name)
    rendered = render_run_status(workspace, review_run.name)
    assert payload["review_queue_status"] == "completed"
    assert payload["review_queue_completed"] == payload["review_queue_total"]
    assert "Review Queue：`completed`" in rendered


@pytest.mark.parametrize("marked", [False, True, "recheck", "wrong", "duplicate", "worker", "empty", "covered"])
def test_queue_approval_cannot_override_host_counterexample(tmp_path: Path, marked: bool | str) -> None:
    from vega.acceptance_submission import read_submission

    repo = _review_repo(tmp_path / "repo", file_count=3, diff_budget=1000)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    path = Path("acceptance/checks.json")
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text(json.dumps({
        "run_id": "run", "candidate_sha": head, "counterexample": marked is True,
        "records": [dict(check="检查", action="观察", result='"counterexample": true', uncovered="无",
                         source="tool_transcript")],
    }), encoding="utf-8")
    supplement = read_submission(tmp_path, path, "run", head)
    if isinstance(marked, str):
        host = json.loads(supplement)
        old = "a" * 40
        host["prior_counterexamples"] = {old: [dict(host["records"][0], result="旧场景")]}
        if marked == "recheck":
            del host["records"]
        else:
            host["rechecks"] = {"wrong": ["b" * 40], "duplicate": [old, old]}.get(marked, [old])
            if marked == "worker":
                host["records"][0]["source"] = "worker_report"
            if marked == "empty":
                host["records"] = []
        supplement = json.dumps(host, ensure_ascii=False)
    reflect = ReflectRuntime(tmp_path).run(repo, acceptance_supplement=supplement)
    runner = QueueReviewer()
    review = ReviewRuntime(tmp_path, runner=runner).run(repo, reflect.name)
    verdict = _read_json(review / "review-verdict.json")
    if marked in {"wrong", "duplicate", "worker", "empty"}:
        assert not runner.prompts and verdict["verdict"] == "needs_human"
        assert "acceptance_supplement_invalid" in _read_json(review / "review-context.json")["evidence_issues"]
        return
    assert len(runner.prompts) >= 2 and _read_json(review / "review-queue.json")["verdict"] == "approve"
    blocked = marked in {True, "recheck"}
    assert verdict["verdict"] == ("needs_human" if blocked else "approve")
    if marked == "recheck":
        assert verdict["needs_human_reason"] == "acceptance_missing"
        assert all("旧场景" in prompt for prompt in runner.prompts)
    elif marked is True:
        assert verdict["needs_human_reason"] == "human_decision" and "反例" in verdict["summary"]
        assert all("宿主报告了反例" in prompt for prompt in runner.prompts)
    assert _read_json(review / "state.json")["status"] == ("needs_human" if blocked else "success")


def test_review_queue_is_not_created_when_single_prompt_fits(
    tmp_path: Path,
) -> None:
    repo = _review_repo(tmp_path / "repo", file_count=1, diff_budget=30000)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reflect_run = ReflectRuntime(workspace).run(repo)
    reviewer = QueueReviewer()

    review_run = ReviewRuntime(workspace, runner=reviewer).run(
        repo,
        reflect_run.name,
    )

    state = _read_json(review_run / "state.json")
    assert len(reviewer.prompts) == 1
    assert not (review_run / "review-queue.json").exists()
    assert state["status"] == "success"
    assert (
        run_status_payload(workspace, review_run.name)["review_queue_status"]
        == "not_used"
    )


def test_review_queue_splits_only_after_prompt_budget_is_exceeded(
    tmp_path: Path,
) -> None:
    repo = _review_repo(
        tmp_path / "repo",
        file_count=3,
        diff_budget=30000,
        prompt_budget=6700,
        changed_lines=20,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reflect_run = ReflectRuntime(workspace).run(repo)
    reviewer = QueueReviewer()

    review_run = ReviewRuntime(workspace, runner=reviewer).run(
        repo,
        reflect_run.name,
    )

    queue = _read_json(review_run / "review-queue.json")
    assert queue["trigger"] == ["prompt_budget"]
    assert queue["status"] == "completed"
    assert len(reviewer.prompts) >= 2
    assert all(item["prompt_chars"] <= 6700 for item in queue["items"])
    assert queue["remaining"] == []


def test_review_queue_preserves_partial_coverage_after_reviewer_timeout(
    tmp_path: Path,
) -> None:
    repo = _review_repo(tmp_path / "repo", file_count=3, diff_budget=1000)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reflect_run = ReflectRuntime(workspace).run(repo)
    reviewer = QueueReviewer(fail_on_call=2)

    review_run = ReviewRuntime(workspace, runner=reviewer).run(
        repo,
        reflect_run.name,
    )

    queue = _read_json(review_run / "review-queue.json")
    state = _read_json(review_run / "state.json")
    verdict = _read_json(review_run / "review-verdict.json")

    assert len(reviewer.prompts) == 2
    assert queue["status"] == "blocked"
    assert queue["covered"]
    assert queue["remaining"]
    assert queue["findings"][0]["title"] == "保留队列 Finding"
    assert state["status"] == "needs_human"
    assert state["current_step"] == "timed_out"
    assert (
        run_status_payload(workspace, review_run.name)["review_queue_status"]
        == "blocked"
    )
    assert verdict["verdict"] == "needs_human"
    assert "Review Queue 未完成" in {
        item["title"] for item in verdict["findings"]
    }


def test_single_oversized_file_keeps_all_review_files_remaining(
    tmp_path: Path,
) -> None:
    repo = _review_repo(
        tmp_path / "repo",
        file_count=1,
        diff_budget=1000,
        changed_lines=80,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reflect_run = ReflectRuntime(workspace).run(repo)
    reviewer = QueueReviewer()

    review_run = ReviewRuntime(workspace, runner=reviewer).run(
        repo,
        reflect_run.name,
    )

    queue = _read_json(review_run / "review-queue.json")
    state = _read_json(review_run / "state.json")
    progress = _read_jsonl(review_run / "progress.jsonl")

    assert reviewer.prompts == []
    assert queue["status"] == "blocked"
    assert queue["covered"] == []
    assert queue["remaining"] == ["src/file_0.py"]
    assert "单个不可拆分文件组" in queue["issue"]
    assert state["status"] == "needs_human"
    assert state["current_step"] == "evidence_truncated"
    assert any(item["event"] == "review_queue_blocked" for item in progress)


def test_required_risk_files_stay_in_one_review_task(tmp_path: Path) -> None:
    repo = _review_repo(
        tmp_path / "repo",
        file_count=3,
        diff_budget=1800,
        required_review_paths=["src/file_0.py", "src/file_1.py"],
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reflect_run = ReflectRuntime(workspace).run(repo)
    reviewer = QueueReviewer()

    review_run = ReviewRuntime(workspace, runner=reviewer).run(
        repo,
        reflect_run.name,
    )

    queue = _read_json(review_run / "review-queue.json")
    target_groups = [item["target_files"] for item in queue["items"]]

    assert queue["status"] == "completed"
    assert ["src/file_0.py", "src/file_1.py"] in target_groups
    assert ["src/file_2.py"] in target_groups
    assert all(
        not (
            "src/file_0.py" in group
            and "src/file_1.py" not in group
        )
        for group in target_groups
    )


def test_review_queue_redacts_each_task_verdict(tmp_path: Path) -> None:
    marker = "sk-review-queue-fake-secret-123456"
    item = ReviewQueueItem(
        item_id="RQ-01",
        status="completed",
        target_files=["src/example.py"],
        covered=["src/example.py"],
        verdict="approve",
        runner_status="success",
        artifact_dir="review-queue/rq-01",
    )
    verdict = ReviewVerdict(
        verdict="approve",
        summary=f"api_key={marker}",
        reviewed_files=["src/example.py"],
        checked_items=["文件覆盖"],
    )

    _write_task_result(
        tmp_path,
        item,
        RunnerResult(
            status="success",
            output="",
            command=["queue-reviewer"],
        ),
        verdict,
    )

    persisted = (
        tmp_path / "review-queue" / "rq-01" / "verdict.json"
    ).read_text(encoding="utf-8")
    assert marker not in persisted
    assert "[REDACTED]" in persisted


def _target_files(prompt: str) -> list[str]:
    section = prompt.split("## 完整变更文件清单", maxsplit=1)[1]
    section = re.split(r"\n## ", section, maxsplit=1)[0]
    return re.findall(r"(?m)^- `([^`]+)`$", section)


def _review_repo(
    path: Path,
    *,
    file_count: int,
    diff_budget: int,
    prompt_budget: int = 60000,
    changed_lines: int = 12,
    required_review_paths: list[str] | None = None,
) -> Path:
    path.mkdir()
    _git(path, "init")
    _git(path, "config", "user.name", "Vega Test")
    _git(path, "config", "user.email", "vega@example.invalid")
    _git(path, "config", "core.autocrlf", "false")
    (path / "src").mkdir()
    for index in range(file_count):
        (path / "src" / f"file_{index}.py").write_text(
            f"VALUE = {index}\n",
            encoding="utf-8",
            newline="\n",
        )
    config_lines = [
        "version: 1",
        "prompt_budget:",
        f"  reviewer_max_chars: {prompt_budget}",
        f"  reviewer_diff_max_chars: {diff_budget}",
    ]
    if required_review_paths:
        config_lines.extend(
            [
                "risk:",
                "  required_reviews:",
                "    - id: queue-risk",
                "      label: 队列高风险文件组",
                "      paths:",
                *[f"        - {item}" for item in required_review_paths],
            ]
        )
    (path / ".vega.yaml").write_text(
        "\n".join(config_lines)
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(path, "add", ".")
    _git(path, "commit", "-m", "测试：初始化 Review Queue 仓库")
    for index in range(file_count):
        lines = [
            f"VALUE_{line:02d} = '{index}-{line:02d}-review-queue-value'"
            for line in range(changed_lines)
        ]
        (path / "src" / f"file_{index}.py").write_text(
            "\n".join(lines) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    return path


def _git(repo: Path, *args: str) -> None:
    process = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert process.returncode == 0, process.stderr


def _read_json(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
