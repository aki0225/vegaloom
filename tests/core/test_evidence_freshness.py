from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

import vega.loop_evidence as loop_evidence_module
from vega.finish_runtime import FinishRuntime
from vega.gate_runtime import GATE_ARTIFACTS, GateRuntime
from vega.loop_evidence_support import capture_current_workspace_snapshot
from vega.loop_runtime import LoopAutomationRuntime
from vega.models import BriefInput
from vega.reflect_runtime import ReflectRuntime
from vega.review_runtime import ReviewRuntime
from vega.runner import RunnerResult
from vega.workspace_check import capture_review_workspace


class StaticRunner:
    def __init__(self, outputs: list[str]) -> None:
        self.outputs = outputs

    def run(
        self,
        prompt: str,
        repo_path: Path,
        *,
        sandbox: str,
        timeout_seconds: int,
        execution_context=None,
    ) -> RunnerResult:
        del prompt, repo_path, sandbox, timeout_seconds, execution_context
        return RunnerResult(
            status="success",
            output=self.outputs.pop(0),
            command=["test-runner"],
        )


class TrackedChangeRunner(StaticRunner):
    """为 auto loop 构造本轮 worker 可归因的 tracked diff。"""

    def run(
        self,
        prompt: str,
        repo_path: Path,
        *,
        sandbox: str,
        timeout_seconds: int,
        execution_context=None,
    ) -> RunnerResult:
        result = super().run(
            prompt,
            repo_path,
            sandbox=sandbox,
            timeout_seconds=timeout_seconds,
            execution_context=execution_context,
        )
        repo_path.joinpath("README.md").write_text(
            "# Demo\nchanged\n",
            encoding="utf-8",
            newline="\n",
        )
        return result


def test_reused_workspace_snapshot_must_match_comparison_binding(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_clean_git_repo(repo)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()
    snapshot = capture_review_workspace(
        repo,
        comparison_base_sha=head_sha,
        comparison_paths=("README.md",),
    )

    reused, issues = capture_current_workspace_snapshot(
        tmp_path,
        repo,
        snapshot,
    )

    assert reused is snapshot
    assert issues == [
        "workspace_snapshot_comparison_base_mismatch",
        "workspace_snapshot_comparison_paths_mismatch",
    ]


def test_workspace_snapshot_rejects_comparison_paths_without_base(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_clean_git_repo(repo)

    snapshot, issues = capture_current_workspace_snapshot(
        tmp_path,
        repo,
        None,
        comparison_paths=("README.md",),
    )

    assert snapshot is None
    assert issues == ["workspace_snapshot_failed"]


def test_finish_rejects_workspace_changes_after_approved_review(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    repo = tmp_path / "repo"
    _init_clean_git_repo(repo)
    loop_run = _create_successful_loop_run(workspace, repo)

    repo.joinpath("README.md").write_text(
        "# Demo\nchanged after review\n",
        encoding="utf-8",
        newline="\n",
    )
    FinishRuntime(workspace).run(loop_run.name)

    state = _read_json(loop_run / "state.json")
    summary = _read_json(loop_run / "finish-summary.json")
    trace = _read_jsonl(loop_run / "trace.jsonl")
    assert state["status"] == "success"
    assert state["current_step"] == "done"
    assert trace[-1]["event"] == "run_finished"
    assert trace[-1]["status"] == "success"
    assert summary["finish_status"] == "needs_human"
    assert summary["loop_status"] == "success"
    assert summary["evidence_freshness"]["fresh"] is False
    assert "workspace_changed_since_review" in summary["evidence_freshness"]["issues"]
    assert any(
        "reviewer 结论对应的工作区快照已变化" in note
        for note in summary["handoff_notes"]
    )
    assert any(
        "Reviewer 结论对应的工作区证据已过期" in limit
        for limit in summary["first_screen"]["evidence_limits"]
    )


def test_loop_rechecks_one_gate_and_rejects_transient_drift(tmp_path, monkeypatch):
    import vega.gate_runtime as gate

    workspace, repo = tmp_path / "workspace", tmp_path / "repo"
    _init_clean_git_repo(repo)
    run = _create_successful_loop_run(workspace, repo)
    original = gate.collect_gate_comparison_evidence
    capture = loop_evidence_module.capture_runtime_workspace
    calls = 0
    readme = repo / "README.md"
    saved = readme.read_bytes()

    def change_during_gate(*args):
        nonlocal calls
        result = original(*args)
        calls += 1
        if calls == 2:
            readme.write_text("漂移", encoding="utf-8")
        return result

    def restore_after_capture(*args, **kwargs):
        snapshot = capture(*args, **kwargs)
        if readme.read_bytes() != saved:
            readme.write_bytes(saved)
        return snapshot

    monkeypatch.setattr(gate, "collect_gate_comparison_evidence", change_during_gate)
    monkeypatch.setattr(loop_evidence_module, "capture_runtime_workspace", restore_after_capture)
    check = loop_evidence_module.validate_loop_evidence_freshness
    assert check(workspace, repo, run).fresh and calls == 1
    stale = check(workspace, repo, run)
    assert readme.read_bytes() == saved
    assert not stale.fresh and "iteration_01_risk_gate_recomputation_failed" in stale.issues
    assert check(workspace, repo, run).fresh and calls == 3

    # 同步修改两份审查副本仍不得覆盖独立重算。
    review = _read_json(run / "state.json")["iterations"][-1]["review_run"]
    for folder in (workspace / "runs" / review, run / "iterations" / "01"):
        path = folder / "review-context.json"
        context = _read_json(path)
        context["risk_gate"]["result"]["changed_files"] = ["other.py"]
        path.write_text(json.dumps(context), encoding="utf-8")
    assert "review_risk_gate_result_mismatch" in check(workspace, repo, run).issues


def test_gate_rejects_rebound_reflect_with_unchanged_workspace(tmp_path, monkeypatch):
    import vega.gate_runtime as gate

    workspace, repo = tmp_path / "workspace", tmp_path / "repo"
    _init_changed_git_repo(repo)
    source = ReflectRuntime(workspace).run(repo)
    original = gate.collect_gate_comparison_evidence

    def rebind(*args):
        evidence = _read_json(source / "review-evidence.json")
        evidence.pop("snapshot_id")
        evidence["captured_at"] = "2026-01-01T00:00:00+00:00"
        evidence["snapshot_id"] = _sha256_json(evidence)
        state = _read_json(source / "state.json")
        state["review_snapshot_id"] = evidence["snapshot_id"]
        _write_json(source / "review-evidence.json", evidence)
        _write_json(source / "state.json", state)
        return original(*args)

    monkeypatch.setattr(gate, "collect_gate_comparison_evidence", rebind)
    with pytest.raises(ValueError, match="风险重算期间 Reflect 证据已变化"):
        gate.evaluate_risk(workspace, repo, source.name)


def test_gate_records_failure_for_reflect_from_another_repository(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    source_repo = tmp_path / "source-repo"
    target_repo = tmp_path / "target-repo"
    _init_changed_git_repo(source_repo)
    _init_changed_git_repo(target_repo)
    reflect_run = ReflectRuntime(workspace).run(source_repo)

    gate_run = GateRuntime(workspace).run(target_repo, reflect_run.name)

    _assert_failed_gate_run(gate_run, "source_repo_mismatch")


def test_gate_records_failure_for_stale_reflect_snapshot(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    reflect_run = ReflectRuntime(workspace).run(repo)
    repo.joinpath("README.md").write_text(
        "# Demo\nchanged after reflect\n",
        encoding="utf-8",
        newline="\n",
    )

    gate_run = GateRuntime(workspace).run(repo, reflect_run.name)

    _assert_failed_gate_run(gate_run, "workspace_changed_since_reflect")


def test_same_repo_runtime_outputs_do_not_stale_review_evidence(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_same_repo_workspace(repo)
    runner = StaticRunner([_review_json("approve")])
    runtime = LoopAutomationRuntime(repo, reviewer_runner=runner)
    loop_run = runtime.start(
        BriefInput(
            mode="bug",
            text="修复 README 展示问题",
            source="test",
            repo_path=str(repo),
        ),
        "assist",
        verify=True,
    )
    repo.joinpath("README.md").write_text(
        "# Demo\nchanged\n",
        encoding="utf-8",
        newline="\n",
    )

    runtime.continue_assist(loop_run.name, repo, verify=True)

    state = _read_json(loop_run / "state.json")
    review_run = repo / "runs" / state["iterations"][0]["review_run"]
    context = _read_json(review_run / "review-context.json")
    freshness = loop_evidence_module.validate_review_evidence_freshness(
        repo,
        repo,
        review_run.name,
    )
    assert runner.outputs == []
    assert state["status"] == "success"
    assert context["evidence_issues"] == []
    verification = _read_json(
        loop_run / "iterations" / "01" / "verification-result.json"
    )
    assert verification["workspace_fingerprint"] == context[
        "reviewer_end_workspace_fingerprint"
    ]
    assert freshness.fresh is True


def test_same_repo_verification_outputs_do_not_block_assist_retry(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_same_repo_workspace(repo)
    runner = StaticRunner(
        [_review_json("request_changes"), _review_json("approve")]
    )
    runtime = LoopAutomationRuntime(repo, reviewer_runner=runner)
    loop_run = runtime.start(
        BriefInput(
            mode="bug",
            text="修复 README 展示问题",
            source="test",
            repo_path=str(repo),
        ),
        "assist",
        verify=True,
    )
    repo.joinpath("README.md").write_text(
        "# Demo\nchanged\n",
        encoding="utf-8",
        newline="\n",
    )

    runtime.continue_assist(loop_run.name, repo, verify=True)

    first_state = _read_json(loop_run / "state.json")
    verification_root = repo / ".tmp" / "vega-verification" / loop_run.name
    assert first_state["status"] == "needs_human"
    assert verification_root.is_dir()
    assert not repo.joinpath("__pycache__").exists()

    runtime.continue_assist(loop_run.name, repo, verify=True)

    state = _read_json(loop_run / "state.json")
    workspace_check = _read_json(
        loop_run / "iterations" / "02" / "workspace-check.json"
    )
    assert runner.outputs == []
    assert state["status"] == "success"
    assert state["current_iteration"] == 2
    assert workspace_check["status"] != "failed"
    assert workspace_check["baseline_ignored_changed"] is False


def test_same_repo_external_ignored_change_still_blocks_reviewer(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_same_repo_workspace(repo)
    repo.joinpath("README.md").write_text(
        "# Demo\nchanged\n",
        encoding="utf-8",
        newline="\n",
    )
    reflect_run = ReflectRuntime(repo).run(repo)
    repo.joinpath("cache.tmp").write_text("changed\n", encoding="utf-8")
    runner = StaticRunner([_review_json("approve")])

    review_run = ReviewRuntime(repo, runner=runner).run(repo, reflect_run.name)

    state = _read_json(review_run / "state.json")
    context = _read_json(review_run / "review-context.json")
    assert runner.outputs == [_review_json("approve")]
    assert state["status"] == "needs_human"
    assert "ignored_manifest_sha256_mismatch" in context["evidence_issues"]
    assert "workspace_changed_since_reflect" in context["evidence_issues"]


def test_gate_rejects_incomplete_ignored_evidence(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    reflect_run = ReflectRuntime(workspace).run(repo)
    state_path = reflect_run / "state.json"
    evidence_path = reflect_run / "review-evidence.json"
    state = _read_json(state_path)
    evidence = _read_json(evidence_path)
    evidence["ignored_manifest_complete"] = False
    evidence["snapshot_id"] = _sha256_json(
        {key: value for key, value in evidence.items() if key != "snapshot_id"}
    )
    state["review_snapshot_id"] = evidence["snapshot_id"]
    _write_json(state_path, state)
    _write_json(evidence_path, evidence)

    gate_run = GateRuntime(workspace).run(repo, reflect_run.name)

    _assert_failed_gate_run(gate_run, "source_ignored_manifest_incomplete")


def test_reflect_freshness_rejects_legacy_review_evidence_schema(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    reflect_run = ReflectRuntime(workspace).run(repo)
    state_path = reflect_run / "state.json"
    evidence_path = reflect_run / "review-evidence.json"
    state = _read_json(state_path)
    evidence = _read_json(evidence_path)
    evidence["schema_version"] = 4
    evidence["ignored_content_complete"] = False
    evidence.pop("ignored_manifest_complete")
    evidence["snapshot_id"] = _sha256_json(
        {key: value for key, value in evidence.items() if key != "snapshot_id"}
    )
    state["review_snapshot_id"] = evidence["snapshot_id"]
    _write_json(state_path, state)
    _write_json(evidence_path, evidence)

    freshness = loop_evidence_module.validate_reflect_evidence_freshness(
        workspace,
        repo,
        reflect_run.name,
    )

    assert freshness.fresh is False
    assert "legacy_review_evidence_requires_refresh" in freshness.issues


def test_reflect_freshness_rejects_current_incomplete_ignored_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    reflect_run = ReflectRuntime(workspace).run(repo)
    original_capture = loop_evidence_module.capture_runtime_workspace

    def incomplete_capture(*args, **kwargs):
        return replace(
            original_capture(*args, **kwargs),
            ignored_manifest_complete=False,
        )

    monkeypatch.setattr(
        loop_evidence_module,
        "capture_runtime_workspace",
        incomplete_capture,
    )

    freshness = loop_evidence_module.validate_reflect_evidence_freshness(
        workspace,
        repo,
        reflect_run.name,
    )

    assert freshness.fresh is False
    assert "current_ignored_manifest_incomplete" in freshness.issues


def test_gate_records_failure_for_reflect_with_mismatched_directory_identity(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    reflect_run = ReflectRuntime(workspace).run(repo)
    state_path = reflect_run / "state.json"
    state = _read_json(state_path)
    state["run_id"] = "forged-reflect-run"
    _write_json(state_path, state)

    gate_run = GateRuntime(workspace).run(repo, reflect_run.name)

    _assert_failed_gate_run(gate_run, "source_run_id_mismatch")


def test_gate_records_failure_for_failed_reflect(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    reflect_run = ReflectRuntime(workspace).run(repo)
    state_path = reflect_run / "state.json"
    state = _read_json(state_path)
    state["status"] = "failed"
    _write_json(state_path, state)

    gate_run = GateRuntime(workspace).run(repo, reflect_run.name)

    _assert_failed_gate_run(gate_run, "source_reflect_not_success")


def test_gate_records_failure_for_tampered_reflection(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    reflect_run = ReflectRuntime(workspace).run(repo)
    reflect_run.joinpath("reflection.md").write_text(
        "# forged reflection\n",
        encoding="utf-8",
    )

    gate_run = GateRuntime(workspace).run(repo, reflect_run.name)

    _assert_failed_gate_run(gate_run, "reflection_hash_mismatch")


def test_gate_records_failure_for_non_string_changed_files_evidence(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    reflect_run = ReflectRuntime(workspace).run(repo)
    state_path = reflect_run / "state.json"
    evidence_path = reflect_run / "review-evidence.json"
    state = _read_json(state_path)
    evidence = _read_json(evidence_path)
    forged_changed_files = [*evidence["changed_files"], {"path": "README.md"}]
    state["changed_files"] = forged_changed_files
    evidence["changed_files"] = forged_changed_files
    evidence["changed_files_sha256"] = _sha256_json(forged_changed_files)
    evidence["snapshot_id"] = _sha256_json(
        {key: value for key, value in evidence.items() if key != "snapshot_id"}
    )
    state["review_snapshot_id"] = evidence["snapshot_id"]
    _write_json(state_path, state)
    _write_json(evidence_path, evidence)

    gate_run = GateRuntime(workspace).run(repo, reflect_run.name)

    _assert_failed_gate_run(gate_run, "evidence_changed_files_invalid")


def test_gate_rejects_changed_files_that_do_not_match_current_workspace(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    reflect_run = ReflectRuntime(workspace).run(repo)
    state_path = reflect_run / "state.json"
    evidence_path = reflect_run / "review-evidence.json"
    state = _read_json(state_path)
    evidence = _read_json(evidence_path)
    forged_changed_files = ["forged.py"]
    state["changed_files"] = forged_changed_files
    evidence["changed_files"] = forged_changed_files
    evidence["changed_files_sha256"] = _sha256_json(forged_changed_files)
    evidence["snapshot_id"] = _sha256_json(
        {key: value for key, value in evidence.items() if key != "snapshot_id"}
    )
    state["review_snapshot_id"] = evidence["snapshot_id"]
    _write_json(state_path, state)
    _write_json(evidence_path, evidence)

    gate_run = GateRuntime(workspace).run(repo, reflect_run.name)

    _assert_failed_gate_run(gate_run, "changed_files_workspace_mismatch")
    diagnostic = _read_json(gate_run / "gate-result.json")["diagnostic"]
    assert "changed_files_mismatch" not in diagnostic
    assert "changed_files_hash_mismatch" not in diagnostic
    assert "snapshot_metadata_invalid" not in diagnostic


def _create_successful_loop_run(workspace: Path, repo: Path) -> Path:
    repo.joinpath(".vega.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "verification:",
                "  commands:",
                "    - python -c \"print('freshness verification passed')\"",
                "  max_commands: 1",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(
        ["git", "add", "--", ".vega.yaml"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=Test",
            "commit",
            "-m",
            "add verification config",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    runtime = LoopAutomationRuntime(
        workspace,
        worker_runner=TrackedChangeRunner(["worker done"]),
        reviewer_runner=StaticRunner([_review_json("approve")]),
    )
    return runtime.start(
        BriefInput(
            mode="feature",
            text="生成可校验的新鲜证据",
            source="test",
            repo_path=str(repo),
        ),
        "auto",
        max_iterations=1,
        verify=True,
    )


def _review_json(verdict: str) -> str:
    return json.dumps(
        {
            "verdict": verdict,
            "summary": "review complete",
            "findings": [],
            "reviewed_files": ["README.md"],
            "checked_items": ["scope", "tests"],
        }
    )


def _init_clean_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    subprocess.run(
        ["git", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "core.autocrlf", "false"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    repo.joinpath("AGENTS.md").write_text(
        "# Rules\n\n- Run tests.\n",
        encoding="utf-8",
        newline="\n",
    )
    repo.joinpath("README.md").write_text(
        "# Demo\n",
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(
        ["git", "add", "--", "AGENTS.md", "README.md"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=Test",
            "commit",
            "-m",
            "init",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_changed_git_repo(repo: Path) -> None:
    _init_clean_git_repo(repo)
    repo.joinpath("README.md").write_text(
        "# Demo\nchanged\n",
        encoding="utf-8",
        newline="\n",
    )


def _init_same_repo_workspace(repo: Path) -> None:
    _init_clean_git_repo(repo)
    repo.joinpath(".gitignore").write_text(
        "runs/\n.tmp/\n__pycache__/\n*.tmp\n",
        encoding="utf-8",
        newline="\n",
    )
    repo.joinpath("verification_probe.py").write_text(
        "VALUE = 'verification probe'\n",
        encoding="utf-8",
        newline="\n",
    )
    repo.joinpath(".vega.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "verification:",
                "  commands:",
                (
                    "    - python -c \"import verification_probe; "
                    "print('same repo verification passed')\" "
                    "{{vega_verification_temp}}"
                ),
                "  max_commands: 1",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(
        [
            "git",
            "add",
            "--",
            ".gitignore",
            ".vega.yaml",
            "verification_probe.py",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=Test",
            "commit",
            "-m",
            "ignore runtime outputs",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _sha256_json(value: object) -> str:
    serialized = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _read_jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _assert_failed_gate_run(run_dir: Path, expected_issue: str) -> None:
    state = _read_json(run_dir / "state.json")
    result = _read_json(run_dir / "gate-result.json")
    trace = _read_jsonl(run_dir / "trace.jsonl")
    eval_text = (run_dir / "eval.md").read_text(encoding="utf-8")

    assert all((run_dir / name).is_file() for name in GATE_ARTIFACTS)
    assert state["status"] == "failed"
    assert state["current_step"] == "risk_evaluation_failed"
    assert state["artifacts"] == GATE_ARTIFACTS
    assert result["status"] == "failed"
    assert result["code"] == "risk_evaluation_failed"
    assert expected_issue in result["diagnostic"]
    assert expected_issue in eval_text
    assert trace[-1]["event"] == "run_finished"
    assert trace[-1]["status"] == "failed"
