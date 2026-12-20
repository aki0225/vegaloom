from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from .loop_artifact_io import (
    matches_gate_integer,
    parse_gate_json,
    parse_gate_report,
    read_gate_texts,
    sha256_text as sha256_text,
)
from .models import GateResult, LoopAutomationState, LoopIterationState
from .redaction import redact_text
from .risk_review_evidence import (
    gate_blocks_reviewer_before_execution,
    gate_result_semantics,
)
from .trace import read_gate_trace_binding
from .tracked_workspace import collect_committed_diff
from .workspace_check import collect_tracked_diff_parts, render_tracked_diff_sections


REPORT_BINDING_START = "<!-- vega-risk-gate-binding\n"
REPORT_BINDING_END = "\n-->"


@dataclass(frozen=True)
class LoopRiskGateArtifactIntegrity:
    """当前 loop iteration 的本地风险门禁证据校验结果。"""

    valid: bool
    issues: tuple[str, ...]
    result: GateResult | None = None


def project_policy_snapshot_eval_results(
    run_dir: Path,
    state: LoopAutomationState,
) -> list[str]:
    expected_hash = state.project_policy_snapshot_sha256
    if expected_hash is None:
        return []
    path = run_dir / "project-policy-snapshot.json"
    if not path.is_file():
        return ["FAIL: project-policy-snapshot.json 不存在"]
    try:
        text = path.read_text(encoding="utf-8")
        payload = json.loads(text)
    except (OSError, json.JSONDecodeError):
        return ["FAIL: project-policy-snapshot.json 不合法"]
    results: list[str] = []
    if sha256_text(text) != expected_hash:
        results.append("FAIL: project policy snapshot hash mismatch")
    if payload != state.project_policy_snapshot:
        results.append("FAIL: project policy snapshot 与 state 不一致")
    if not results:
        results.append("PASS: project policy snapshot 与根状态绑定")
    return results


def collect_gate_diff_check(
    repo_path: Path,
    *,
    comparison_base_sha: str | None = None,
    comparison_paths: tuple[str, ...] = (),
) -> str:
    """独立收集 staged/unstaged 空白错误，避免沿用可被篡改的 Reflect 文本。"""
    staged, unstaged = collect_tracked_diff_parts(repo_path, ["--check"])
    committed = collect_committed_diff(
        repo_path,
        comparison_base_sha,
        ["--check"],
        comparison_paths=comparison_paths,
    )
    return redact_text(
        render_tracked_diff_sections(
            staged,
            unstaged,
            committed_diff=committed,
            comparison_base_sha=comparison_base_sha,
        )
    )


def validated_reflect_changed_files(reflect_state: dict[str, object]) -> list[str]:
    """读取经过 freshness 绑定的变更文件列表，并拒绝宽松类型转换。"""
    changed_files = reflect_state.get("changed_files")
    if not isinstance(changed_files, list) or not all(
        isinstance(item, str) for item in changed_files
    ):
        raise ValueError("Gate source reflect changed_files 不合法。")
    return changed_files


def render_risk_gate_report_binding(
    *,
    status: str,
    iteration: int,
    source_run: str,
    result_sha256: str,
    risk: str | None,
    recommendation: str | None,
) -> str:
    """在 Markdown 报告中写入机器可校验的绑定元数据。

    报告文本哈希只能证明“这份文本没有被静默替换”，不能证明文本本身引用的是
    当前 iteration 的 Reflect 与 Gate result。这里使用固定注释包裹 JSON，既不干扰
    人类阅读，又能让 Finish/Goal 对两份风险门禁产物做语义绑定校验。
    """
    payload = {
        "schema_version": 1,
        "status": status,
        "iteration": iteration,
        "source_run": source_run,
        "result_sha256": result_sha256,
        "risk": risk,
        "recommendation": recommendation,
    }
    return (
        "## 证据绑定\n\n"
        + REPORT_BINDING_START
        + json.dumps(payload, ensure_ascii=False, sort_keys=True)
        + REPORT_BINDING_END
        + "\n"
    )


def validate_iteration_risk_gate_artifacts(
    iteration_dir: Path,
    iteration: LoopIterationState,
    *,
    workspace: Path | None = None,
    repo_path: Path | None = None,
    trace_path: Path | None = None,
    review_snapshot_id: str | None = None,
) -> LoopRiskGateArtifactIntegrity:
    """校验 loop 内风险门禁产物与 iteration state 是否绑定一致。

    loop 内的风险门禁不创建独立 Gate run，因此必须把结果、报告哈希、来源 Reflect
    以及 iteration 编号一并写入当前 iteration state。否则删除或替换本地产物后，
    后续 Finish 可能错误地沿用已失去依据的 reviewer approve。
    """
    issues: list[str] = []
    result_path = iteration_dir / "risk-gate-result.json"
    report_path = iteration_dir / "risk-gate-report.md"

    if iteration.risk_gate_status == "skipped":
        return _validate_skipped_gate(iteration, result_path, report_path)

    if not iteration.reflect_run:
        issues.append("risk_gate_reflect_run_missing")
    if iteration.risk_gate_source_run != iteration.reflect_run:
        issues.append("risk_gate_source_mismatch")

    result_text, report_text = read_gate_texts(
        result_path, report_path, iteration.risk_gate_result_sha256, iteration.risk_gate_report_sha256,
        "risk_gate", issues,
    )
    report_binding = parse_gate_report(
        report_text, REPORT_BINDING_START, REPORT_BINDING_END, "risk_gate_report_binding", issues,
    )
    payload = parse_gate_json(result_text, "risk_gate_result", issues)
    if payload is None:
        return _integrity(issues)

    if not matches_gate_integer(payload.get("schema_version"), 1):
        issues.append("risk_gate_schema_unsupported")
    if payload.get("status") != iteration.risk_gate_status:
        issues.append("risk_gate_status_mismatch")
    if not matches_gate_integer(payload.get("iteration"), iteration.iteration):
        issues.append("risk_gate_iteration_mismatch")
    if payload.get("source_run") != iteration.reflect_run:
        issues.append("risk_gate_result_source_mismatch")

    result: GateResult | None = None
    if iteration.risk_gate_status == "success":
        result = _validate_success_result(payload, iteration, issues)
        if result:
            _validate_result_policy(result, issues)
            _validate_recomputed_result(workspace, repo_path, iteration, result, issues, review_snapshot_id)
    else:
        if not isinstance(payload.get("code"), str) or not payload["code"].strip():
            issues.append("risk_gate_failure_code_missing")
        if iteration.risk_gate_risk is not None or iteration.risk_gate_recommendation is not None:
            issues.append("risk_gate_failed_state_inconsistent")

    _validate_report_binding(report_binding, iteration, result, issues)
    _validate_trace_binding(trace_path, iteration, result, issues)
    if (iteration.review_run or iteration.verdict is not None) and (
        iteration.risk_gate_status != "success"
    ):
        issues.append("risk_gate_required_for_review")
    return _integrity(issues, result=result)


def _validate_skipped_gate(
    iteration: LoopIterationState, result_path: Path, report_path: Path,
) -> LoopRiskGateArtifactIntegrity:
    issues: list[str] = []
    if result_path.exists():
        issues.append("risk_gate_result_unexpected")
    if report_path.exists():
        issues.append("risk_gate_report_unexpected")
    if any(
        value is not None
        for value in (
            iteration.risk_gate_source_run,
            iteration.risk_gate_risk,
            iteration.risk_gate_recommendation,
            iteration.risk_gate_result_sha256,
            iteration.risk_gate_report_sha256,
        )
    ):
        issues.append("risk_gate_state_unexpected")
    if iteration.review_run or iteration.verdict is not None:
        issues.append("risk_gate_required_for_review")
    return _integrity(issues)


def _validate_success_result(
    payload: dict[str, object], iteration: LoopIterationState, issues: list[str],
) -> GateResult | None:
    result = None
    try:
        result = GateResult.model_validate(payload)
    except ValidationError:
        issues.append("risk_gate_result_schema_invalid")
    else:
        if result.risk != iteration.risk_gate_risk:
            issues.append("risk_gate_risk_mismatch")
        if result.recommendation != iteration.risk_gate_recommendation:
            issues.append("risk_gate_recommendation_mismatch")
    if iteration.risk_gate_risk is None:
        issues.append("risk_gate_risk_missing")
    if iteration.risk_gate_recommendation is None:
        issues.append("risk_gate_recommendation_missing")
    if result and _reviewer_evidence_present(iteration):
        if gate_blocks_reviewer_before_execution(result) or (
            result.recommendation == "human-review"
            and iteration.verdict not in {"needs_human", "request_changes"}
        ):
            issues.append("risk_gate_human_review_bypassed")
    return result


def _reviewer_evidence_present(iteration: LoopIterationState) -> bool:
    return (
        iteration.reviewer_status != "skipped"
        or iteration.review_run is not None
        or iteration.verdict is not None
    )


def _validate_report_binding(
    binding: dict[str, object] | None,
    iteration: LoopIterationState,
    result: GateResult | None,
    issues: list[str],
) -> None:
    if binding is None:
        return
    if not matches_gate_integer(binding.get("schema_version"), 1):
        issues.append("risk_gate_report_binding_schema_unsupported")
    if binding.get("status") != iteration.risk_gate_status:
        issues.append("risk_gate_report_status_mismatch")
    if not matches_gate_integer(binding.get("iteration"), iteration.iteration):
        issues.append("risk_gate_report_iteration_mismatch")
    if binding.get("source_run") != iteration.reflect_run:
        issues.append("risk_gate_report_source_mismatch")
    if binding.get("result_sha256") != iteration.risk_gate_result_sha256:
        issues.append("risk_gate_report_result_hash_mismatch")
    expected_risk = result.risk if result else None
    expected_recommendation = result.recommendation if result else None
    if binding.get("risk") != expected_risk:
        issues.append("risk_gate_report_risk_mismatch")
    if binding.get("recommendation") != expected_recommendation:
        issues.append("risk_gate_report_recommendation_mismatch")


def _validate_result_policy(result: GateResult, issues: list[str]) -> None:
    """校验风险等级、建议与原因严重级别之间的确定性映射。"""
    severities = {reason.severity for reason in result.reasons}
    expected_risk = (
        "high"
        if "high" in severities
        else "medium"
        if "medium" in severities
        else "low"
    )
    expected_recommendation = {
        "low": "self-check",
        "medium": "isolated-review",
        "high": "human-review",
    }[expected_risk]
    if result.risk != expected_risk:
        issues.append("risk_gate_result_risk_inconsistent")
    if result.recommendation != expected_recommendation:
        issues.append("risk_gate_result_recommendation_inconsistent")


def _validate_recomputed_result(
    workspace: Path | None,
    repo_path: Path | None,
    iteration: LoopIterationState,
    result: GateResult,
    issues: list[str],
    review_snapshot_id: str | None,
) -> None:
    """以已绑定 Reflect 和当前可信快照重算风险结论，拒绝只改本地产物的降级。"""
    if workspace is None or repo_path is None or not iteration.reflect_run:
        return
    try:
        # gate_runtime 在模块加载时依赖 loop_evidence；这里延迟导入以避免循环依赖。
        from .gate_runtime import evaluate_risk

        expected = evaluate_risk(workspace, repo_path, iteration.reflect_run, review_snapshot_id=review_snapshot_id)
    except Exception:  # noqa: BLE001 - 重算失败不能把旧结果视为可信
        issues.append("risk_gate_recomputation_failed")
        return
    if gate_result_semantics(expected) != gate_result_semantics(result):
        issues.append("risk_gate_recomputed_result_mismatch")


def _validate_trace_binding(
    trace_path: Path | None,
    iteration: LoopIterationState,
    result: GateResult | None,
    issues: list[str],
) -> None:
    binding = read_gate_trace_binding(
        trace_path, "risk_gate", iteration.iteration, iteration.risk_gate_status, issues,
    )
    if binding is None:
        return
    _, event = binding
    if event.get("status") != iteration.risk_gate_status:
        issues.append("risk_gate_trace_status_mismatch")
    if event.get("source_run") != iteration.risk_gate_source_run:
        issues.append("risk_gate_trace_source_mismatch")
    if event.get("result_sha256") != iteration.risk_gate_result_sha256:
        issues.append("risk_gate_trace_result_hash_mismatch")
    if event.get("report_sha256") != iteration.risk_gate_report_sha256:
        issues.append("risk_gate_trace_report_hash_mismatch")
    if result:
        if event.get("risk") != result.risk:
            issues.append("risk_gate_trace_risk_mismatch")
        if event.get("recommendation") != result.recommendation:
            issues.append("risk_gate_trace_recommendation_mismatch")


def _integrity(
    issues: list[str],
    *,
    result: GateResult | None = None,
) -> LoopRiskGateArtifactIntegrity:
    unique_issues = tuple(dict.fromkeys(issues))
    return LoopRiskGateArtifactIntegrity(
        valid=not unique_issues,
        issues=unique_issues,
        result=result if not unique_issues else None,
    )
