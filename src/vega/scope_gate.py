from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .comparison_binding import scope_gate_comparison_issues
from .loop_artifact_io import (
    matches_gate_integer,
    parse_gate_json,
    parse_gate_report,
    read_gate_texts,
    sha256_text as _sha256_text,
)
from .models import LoopIterationState, ScopeGateViolation
from .project_config import ScopeConfig, scope_policy_sha256
from .redaction import redact_text
from .scope_path_matching import (
    matching_patterns as _matching_patterns,
    path_matches_pattern as _match_scope_path_pattern,
    scope_paths_are_case_insensitive as _scope_paths_are_case_insensitive,
)
from .scope_gate_reporting import (
    REPORT_BINDING_END,
    REPORT_BINDING_START,
    render_scope_gate_report as _render_scope_gate_report,
)
from .trace import TraceWriter, read_gate_trace_binding
from .workspace_check import capture_tracked_scope_snapshot

SCOPE_GATE_RESULT_ARTIFACT = "scope-gate-result.json"
SCOPE_GATE_REPORT_ARTIFACT = "scope-gate-report.md"
SCOPE_GATE_POST_VERIFICATION_RESULT_ARTIFACT = "scope-gate-post-verification-result.json"
SCOPE_GATE_POST_VERIFICATION_REPORT_ARTIFACT = "scope-gate-post-verification-report.md"
SCOPE_GATE_PRE_REVIEW_RESULT_ARTIFACT = "scope-gate-pre-review-result.json"
SCOPE_GATE_PRE_REVIEW_REPORT_ARTIFACT = "scope-gate-pre-review-report.md"
ScopeGatePhase = Literal["pre_verification", "post_verification", "pre_review"]


class ScopeGateResult(BaseModel):
    """一次精确路径范围检查的完整、可落盘结果。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    status: Literal["skipped", "success", "failed"]
    iteration: int = Field(ge=1)
    phase: ScopeGatePhase
    scope_policy_sha256: str | None = None
    expected_head_sha: str | None = None
    current_head_sha: str | None = None
    comparison_base_sha: str | None = None
    comparison_paths: list[str] = Field(default_factory=list)
    workspace_status_sha256: str | None = None
    index_flags_sha256: str | None = None
    changed_paths_sha256: str | None = None
    allowed_paths: list[str] = Field(default_factory=list)
    forbidden_paths: list[str] = Field(default_factory=list)
    committed_changed_files: list[str] = Field(default_factory=list)
    staged_changed_files: list[str] = Field(default_factory=list)
    unstaged_changed_files: list[str] = Field(default_factory=list)
    untracked_changed_files: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    unsafe_index_paths: list[str] = Field(default_factory=list)
    violations: list[ScopeGateViolation] = Field(default_factory=list)
    failure_code: str | None = None
    diagnostic: str | None = None


@dataclass(frozen=True)
class LoopScopeGateEvidence:
    """iteration-local scope gate 的落盘证据摘要。"""

    result: ScopeGateResult
    result_sha256: str
    report_sha256: str

    @property
    def passed(self) -> bool:
        return self.result.status in {"skipped", "success"}


@dataclass(frozen=True)
class LoopScopeGateArtifactIntegrity:
    """scope gate artifact 与 iteration state 的绑定校验结果。"""

    valid: bool
    issues: tuple[str, ...]
    evaluated: bool
    result: ScopeGateResult | None = None


def evaluate_scope_gate(
    repo_path: Path,
    scope: ScopeConfig,
    *,
    iteration: int,
    phase: ScopeGatePhase,
    expected_head_sha: str | None = None,
    expected_policy_sha256: str | None = None,
    comparison_base_sha: str | None = None,
    comparison_paths: tuple[str, ...] = (),
) -> ScopeGateResult:
    """读取 staged、unstaged 与 untracked 变更，并按精确仓库相对 glob 判定范围。

    禁止规则优先于允许规则；只要有一条越界路径，整体结果即为 failed。此函数不清理、
    不回滚、也不尝试阻止操作系统写入，只提供后续流程必须遵守的 fail-closed 决策。
    """
    policy_sha256 = scope_policy_sha256(scope)
    try:
        repo = repo_path.resolve()
        snapshot = capture_tracked_scope_snapshot(
            repo,
            include_untracked=True,
            comparison_base_sha=comparison_base_sha,
            comparison_paths=comparison_paths,
        )
        case_sensitive = not _scope_paths_are_case_insensitive(repo)
    except Exception as exc:  # noqa: BLE001 - Git 读取失败必须停止后续自动流程
        return ScopeGateResult(
            status="failed",
            iteration=iteration,
            phase=phase,
            scope_policy_sha256=policy_sha256,
            expected_head_sha=expected_head_sha,
            allowed_paths=list(scope.allowed_paths),
            forbidden_paths=list(scope.forbidden_paths),
            failure_code="scope_evaluation_failed",
            diagnostic=redact_text(f"{type(exc).__name__}: {exc}")[:1000],
        )

    raw_committed_files = list(snapshot.committed_files)
    raw_staged_files = list(snapshot.staged_files)
    raw_unstaged_files = list(snapshot.unstaged_files)
    raw_untracked_files = list(snapshot.untracked_files)
    changed_paths_sha256 = snapshot.changed_paths_sha256
    committed_files, committed_redacted = _safe_machine_paths(
        raw_committed_files
    )
    staged_files, staged_redacted = _safe_machine_paths(raw_staged_files)
    unstaged_files, unstaged_redacted = _safe_machine_paths(raw_unstaged_files)
    untracked_files, untracked_redacted = _safe_machine_paths(raw_untracked_files)
    unsafe_index_paths, _ = _safe_machine_paths(
        list(snapshot.unsafe_index_paths)
    )
    changed_files = list(
        dict.fromkeys(
            [
                *committed_files,
                *staged_files,
                *unstaged_files,
                *untracked_files,
            ]
        )
    )
    result_context = {
        "iteration": iteration,
        "phase": phase,
        "scope_policy_sha256": policy_sha256,
        "expected_head_sha": expected_head_sha,
        "current_head_sha": snapshot.head_sha,
        "comparison_base_sha": snapshot.comparison_base_sha,
        "comparison_paths": list(snapshot.comparison_paths),
        "workspace_status_sha256": snapshot.status_sha256,
        "index_flags_sha256": snapshot.index_flags_sha256,
        "changed_paths_sha256": changed_paths_sha256,
        "allowed_paths": list(scope.allowed_paths),
        "forbidden_paths": list(scope.forbidden_paths),
        "committed_changed_files": committed_files,
        "staged_changed_files": staged_files,
        "unstaged_changed_files": unstaged_files,
        "untracked_changed_files": untracked_files,
        "changed_files": changed_files,
        "unsafe_index_paths": unsafe_index_paths,
    }
    if expected_policy_sha256 and policy_sha256 != expected_policy_sha256:
        return ScopeGateResult(
            status="failed",
            **result_context,
            failure_code="scope_policy_mismatch",
            diagnostic="当前 scope 规则与 loop 启动时策略摘要不一致。",
        )
    if expected_head_sha and snapshot.head_sha != expected_head_sha:
        return ScopeGateResult(
            status="failed",
            **result_context,
            failure_code="scope_head_changed",
            diagnostic="Git HEAD 在 loop 启动后发生变化；已拒绝继续自动验证或审查。",
        )
    if unsafe_index_paths:
        return ScopeGateResult(
            status="failed",
            **result_context,
            failure_code="scope_index_flags_unsafe",
            diagnostic=(
                "仓库存在 assume-unchanged 或 skip-worktree 标记；"
                "Git 状态无法作为完整范围证据。"
            ),
        )
    if (
        committed_redacted
        or staged_redacted
        or unstaged_redacted
        or untracked_redacted
    ):
        return ScopeGateResult(
            status="failed",
            **result_context,
            failure_code="scope_path_identity_unsafe",
            diagnostic="工作区变更包含会触发脱敏的路径；无法安全保存稳定机器身份。",
        )
    if not scope.allowed_paths and not scope.forbidden_paths:
        return ScopeGateResult(
            status="skipped",
            **result_context,
        )

    violations: list[ScopeGateViolation] = []
    for path in changed_files:
        if not _is_safe_repo_relative_path(path):
            violations.append(
                ScopeGateViolation(
                    code="unsafe_changed_path",
                    path=path,
                )
            )
            continue
        forbidden_matches = _matching_patterns(
            path,
            scope.forbidden_paths,
            case_sensitive=case_sensitive,
        )
        if forbidden_matches:
            violations.append(
                ScopeGateViolation(
                    code="forbidden_path",
                    path=path,
                    matched_patterns=forbidden_matches,
                )
            )
            continue
        if scope.allowed_paths:
            allowed_matches = _matching_patterns(
                path,
                scope.allowed_paths,
                case_sensitive=case_sensitive,
            )
            if not allowed_matches:
                violations.append(
                    ScopeGateViolation(
                        code="outside_allowed_paths",
                        path=path,
                    )
                )

    return ScopeGateResult(
        status="failed" if violations else "success",
        **result_context,
        violations=violations,
    )


def write_loop_scope_gate_evidence(
    repo_path: Path,
    scope: ScopeConfig,
    iteration_dir: Path,
    trace: TraceWriter,
    *,
    iteration: int,
    phase: ScopeGatePhase,
    expected_head_sha: str | None = None,
    expected_policy_sha256: str | None = None,
    comparison_base_sha: str | None = None,
    comparison_paths: tuple[str, ...] = (),
) -> LoopScopeGateEvidence:
    """执行 scope gate，并把结果、报告和 trace 与当前 iteration 绑定。"""
    result = evaluate_scope_gate(
        repo_path,
        scope,
        iteration=iteration,
        phase=phase,
        expected_head_sha=expected_head_sha,
        expected_policy_sha256=expected_policy_sha256,
        comparison_base_sha=comparison_base_sha,
        comparison_paths=comparison_paths,
    )
    result_text = json.dumps(
        result.model_dump(mode="json"),
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    result_artifact, report_artifact = _artifact_names(phase)
    result_path = iteration_dir / result_artifact
    result_path.write_text(result_text, encoding="utf-8", newline="\n")
    result_sha256 = _sha256_text(result_text)

    report_text = _render_scope_gate_report(result, result_sha256)
    report_path = iteration_dir / report_artifact
    report_path.write_text(report_text, encoding="utf-8", newline="\n")
    report_sha256 = _sha256_text(report_text)

    event = "scope_gate_failed" if result.status == "failed" else "scope_gate_finished"
    trace.write(
        event,
        iteration=iteration,
        phase=phase,
        status=result.status,
        changed_files=result.changed_files,
        violation_codes=[violation.code for violation in result.violations],
        failure_code=result.failure_code,
        result_sha256=result_sha256,
        report_sha256=report_sha256,
    )
    return LoopScopeGateEvidence(
        result=result,
        result_sha256=result_sha256,
        report_sha256=report_sha256,
    )


def scope_gate_state_fields(
    evidence: LoopScopeGateEvidence,
    *,
    phase: ScopeGatePhase,
) -> dict[str, object]:
    """将 artifact 摘要写入 iteration state，供 eval 与 Finish 交叉校验。"""
    if phase == "post_verification":
        return {
            "scope_gate_post_verification_status": evidence.result.status,
            "scope_gate_post_verification_changed_files": evidence.result.changed_files,
            "scope_gate_post_verification_violations": evidence.result.violations,
            "scope_gate_post_verification_result_sha256": evidence.result_sha256,
            "scope_gate_post_verification_report_sha256": evidence.report_sha256,
        }
    if phase == "pre_review":
        return {
            "scope_gate_pre_review_status": evidence.result.status,
            "scope_gate_pre_review_changed_files": evidence.result.changed_files,
            "scope_gate_pre_review_violations": evidence.result.violations,
            "scope_gate_pre_review_result_sha256": evidence.result_sha256,
            "scope_gate_pre_review_report_sha256": evidence.report_sha256,
        }
    return {
        "scope_gate_status": evidence.result.status,
        "scope_gate_changed_files": evidence.result.changed_files,
        "scope_gate_violations": evidence.result.violations,
        "scope_gate_result_sha256": evidence.result_sha256,
        "scope_gate_report_sha256": evidence.report_sha256,
    }


def validate_iteration_scope_gate_artifacts(
    iteration_dir: Path,
    iteration: LoopIterationState,
    *,
    phase: ScopeGatePhase,
    repo_path: Path | None = None,
    trace_path: Path | None = None,
    required: bool = False,
    expected_head_sha: str | None = None,
    expected_policy_sha256: str | None = None,
    comparison_base_sha: str | None = None,
    comparison_paths: tuple[str, ...] = (),
) -> LoopScopeGateArtifactIntegrity:
    """校验 scope gate 的 result/report/state/trace，并对最新 iteration 重算。

    老 run 或在 workspace gate 前停止的 iteration 不会包含该证据；一旦已经进入
    verification、Reflect 或 reviewer，则 scope gate 必须有可校验的 binding。
    """
    result_artifact, report_artifact = _artifact_names(phase)
    result_path = iteration_dir / result_artifact
    report_path = iteration_dir / report_artifact
    state_fields = _state_fields(iteration, phase)
    has_artifact = result_path.exists() or report_path.exists()
    state_has_binding = any(
        [
            bool(state_fields["changed_files"]),
            bool(state_fields["violations"]),
            state_fields["result_sha256"] is not None,
            state_fields["report_sha256"] is not None,
        ]
    )
    downstream_started = _downstream_started(iteration, phase)
    if not has_artifact and not state_has_binding:
        issues = (
            ["scope_gate_required_before_downstream_steps"]
            if required and downstream_started
            else []
        )
        return _integrity(issues, evaluated=False)

    issues: list[str] = []
    result_text, report_text = read_gate_texts(
        result_path, report_path, state_fields["result_sha256"], state_fields["report_sha256"],
        "scope_gate", issues,
    )
    payload = parse_gate_json(result_text, "scope_gate_result", issues)
    report_binding = parse_gate_report(
        report_text, REPORT_BINDING_START, REPORT_BINDING_END, "scope_gate_report_binding", issues,
    )
    if payload is None:
        return _integrity(issues, evaluated=True)

    if not matches_gate_integer(payload.get("schema_version"), 1):
        issues.append("scope_gate_result_schema_invalid")
    try:
        result = ScopeGateResult.model_validate(payload)
    except ValidationError:
        issues.append("scope_gate_result_schema_invalid")
        return _integrity(issues, evaluated=True)

    if result.status != state_fields["status"]:
        issues.append("scope_gate_status_mismatch")
    if not matches_gate_integer(payload.get("iteration"), iteration.iteration):
        issues.append("scope_gate_iteration_mismatch")
    if result.phase != phase:
        issues.append("scope_gate_phase_mismatch")
    if (
        expected_policy_sha256 is not None
        and result.scope_policy_sha256 != expected_policy_sha256
    ):
        issues.append("scope_gate_policy_hash_mismatch")
    if expected_head_sha is not None and result.expected_head_sha != expected_head_sha:
        issues.append("scope_gate_expected_head_mismatch")
    issues.extend(
        scope_gate_comparison_issues(
            result.comparison_base_sha,
            result.comparison_paths,
            comparison_base_sha,
            comparison_paths,
        )
    )
    _validate_scope_outcome(result, state_fields, downstream_started, issues)
    _validate_report_binding(report_binding, iteration, phase, state_fields, issues)
    _validate_trace_binding(
        trace_path,
        iteration,
        phase,
        state_fields,
        result,
        issues,
        required=required,
    )
    _validate_recomputed_result(
        repo_path,
        result,
        issues,
        expected_head_sha=expected_head_sha,
        expected_policy_sha256=expected_policy_sha256,
        comparison_base_sha=comparison_base_sha,
        comparison_paths=comparison_paths,
    )
    return _integrity(issues, evaluated=True, result=result)


def _validate_scope_outcome(
    result: ScopeGateResult,
    state_fields: dict[str, object],
    downstream_started: bool,
    issues: list[str],
) -> None:
    if result.changed_files != state_fields["changed_files"]:
        issues.append("scope_gate_changed_files_mismatch")
    if _violations_payload(result.violations) != _violations_payload(state_fields["violations"]):
        issues.append("scope_gate_violations_mismatch")
    if result.status == "skipped" and (result.allowed_paths or result.forbidden_paths):
        issues.append("scope_gate_skipped_with_rules")
    if result.status == "success" and (result.violations or result.failure_code):
        issues.append("scope_gate_success_result_inconsistent")
    if result.status == "failed" and not (result.violations or result.failure_code):
        issues.append("scope_gate_failure_reason_missing")
    if result.status == "failed" and downstream_started:
        issues.append("scope_gate_failure_bypassed")


def _safe_machine_paths(paths: list[str]) -> tuple[list[str], bool]:
    safe_paths: list[str] = []
    redacted = False
    for path in paths:
        safe_path = redact_text(path)
        if safe_path != path:
            redacted = True
            safe_path = f"<redacted-path-{_sha256_text(path)[:16]}>"
        safe_paths.append(safe_path)
    return safe_paths, redacted


def _path_matches_pattern(
    path: str,
    pattern: str,
    *,
    case_sensitive: bool = True,
) -> bool:
    return _match_scope_path_pattern(
        path,
        pattern,
        case_sensitive=case_sensitive,
    )


def _is_safe_repo_relative_path(path: str) -> bool:
    if not path or path != path.strip():
        return False
    if any(character in path for character in ("\r", "\n", "\0")):
        return False
    if any(unicodedata.category(character) in {"Cc", "Cf"} for character in path):
        return False
    if path.startswith(("/", "\\")) or "\\" in path:
        return False
    if len(path) >= 2 and path[0].isalpha() and path[1] == ":":
        return False
    return all(segment not in {"", ".", ".."} for segment in path.split("/"))


def _artifact_names(phase: ScopeGatePhase) -> tuple[str, str]:
    if phase == "post_verification":
        return (
            SCOPE_GATE_POST_VERIFICATION_RESULT_ARTIFACT,
            SCOPE_GATE_POST_VERIFICATION_REPORT_ARTIFACT,
        )
    if phase == "pre_review":
        return SCOPE_GATE_PRE_REVIEW_RESULT_ARTIFACT, SCOPE_GATE_PRE_REVIEW_REPORT_ARTIFACT
    return SCOPE_GATE_RESULT_ARTIFACT, SCOPE_GATE_REPORT_ARTIFACT


def _state_fields(
    iteration: LoopIterationState,
    phase: ScopeGatePhase,
) -> dict[str, object]:
    if phase == "post_verification":
        return {
            "status": iteration.scope_gate_post_verification_status,
            "changed_files": iteration.scope_gate_post_verification_changed_files,
            "violations": iteration.scope_gate_post_verification_violations,
            "result_sha256": iteration.scope_gate_post_verification_result_sha256,
            "report_sha256": iteration.scope_gate_post_verification_report_sha256,
        }
    if phase == "pre_review":
        return {
            "status": iteration.scope_gate_pre_review_status,
            "changed_files": iteration.scope_gate_pre_review_changed_files,
            "violations": iteration.scope_gate_pre_review_violations,
            "result_sha256": iteration.scope_gate_pre_review_result_sha256,
            "report_sha256": iteration.scope_gate_pre_review_report_sha256,
        }
    return {
        "status": iteration.scope_gate_status,
        "changed_files": iteration.scope_gate_changed_files,
        "violations": iteration.scope_gate_violations,
        "result_sha256": iteration.scope_gate_result_sha256,
        "report_sha256": iteration.scope_gate_report_sha256,
    }


def _downstream_started(iteration: LoopIterationState, phase: ScopeGatePhase) -> bool:
    if phase == "post_verification":
        return any(
            [
                iteration.reflect_run is not None,
                iteration.reviewer_status != "skipped",
                iteration.review_run is not None,
                iteration.verdict is not None,
            ]
        )
    if phase == "pre_review":
        return any(
            [
                iteration.risk_gate_status != "skipped",
                iteration.reviewer_status != "skipped",
                iteration.review_run is not None,
                iteration.verdict is not None,
            ]
        )
    return any(
        [
            iteration.verification_status != "skipped",
            iteration.reflect_run is not None,
            iteration.reviewer_status != "skipped",
            iteration.review_run is not None,
            iteration.verdict is not None,
        ]
    )


def _validate_report_binding(
    binding: dict[str, object] | None,
    iteration: LoopIterationState,
    phase: ScopeGatePhase,
    state_fields: dict[str, object],
    issues: list[str],
) -> None:
    if binding is None:
        return
    if not matches_gate_integer(binding.get("schema_version"), 1):
        issues.append("scope_gate_report_binding_schema_unsupported")
    if binding.get("status") != state_fields["status"]:
        issues.append("scope_gate_report_status_mismatch")
    if not matches_gate_integer(binding.get("iteration"), iteration.iteration):
        issues.append("scope_gate_report_iteration_mismatch")
    if binding.get("phase") != phase:
        issues.append("scope_gate_report_phase_mismatch")
    if binding.get("result_sha256") != state_fields["result_sha256"]:
        issues.append("scope_gate_report_result_hash_mismatch")


def _validate_trace_binding(
    trace_path: Path | None,
    iteration: LoopIterationState,
    phase: ScopeGatePhase,
    state_fields: dict[str, object],
    result: ScopeGateResult,
    issues: list[str],
    *,
    required: bool,
) -> None:
    binding = read_gate_trace_binding(
        trace_path, "scope_gate", iteration.iteration, result.status, issues, phase=phase,
    )
    if binding is None:
        return
    events, event = binding
    if event.get("status") != state_fields["status"]:
        issues.append("scope_gate_trace_status_mismatch")
    if event.get("result_sha256") != state_fields["result_sha256"]:
        issues.append("scope_gate_trace_result_hash_mismatch")
    if event.get("report_sha256") != state_fields["report_sha256"]:
        issues.append("scope_gate_trace_report_hash_mismatch")
    if event.get("changed_files") != result.changed_files:
        issues.append("scope_gate_trace_changed_files_mismatch")
    if event.get("violation_codes") != [
        violation.code for violation in result.violations
    ]:
        issues.append("scope_gate_trace_violation_codes_mismatch")
    if event.get("failure_code") != result.failure_code:
        issues.append("scope_gate_trace_failure_code_mismatch")
    if required:
        _validate_trace_phase_order(events, iteration, phase, issues)


def _validate_trace_phase_order(
    events: list[dict[str, object]],
    iteration: LoopIterationState,
    phase: ScopeGatePhase,
    issues: list[str],
) -> None:
    phases = ["pre_verification", "post_verification", "pre_review"]
    required = phases[:phases.index(phase) + 1]
    current = [event for event in events if event.get("iteration") == iteration.iteration]
    gates = [
        (index, event.get("phase"))
        for index, event in enumerate(current)
        if event["event"] in ("scope_gate_finished", "scope_gate_failed")
        and event.get("phase") in required
    ]
    if [name for _, name in gates] != required:
        issues.append("scope_gate_trace_phase_order_invalid")
        return

    # 每个必需的父事件只能出现一次，并且必须落在对应门禁之间。
    parents: dict[str, tuple[int, int]] = {}
    pre = gates[0][0]
    if iteration.worker_status == "success":
        parents["worker_finished"] = (-1, pre)
    if len(gates) >= 2 and iteration.verification_status in {"passed", "failed"}:
        parents["verification_finished"] = (pre, gates[1][0])
    if phase == "pre_review":
        review = gates[2][0]
        if iteration.reflect_run is not None:
            parents["reflect_finished"] = (gates[1][0], review)
        if (
            iteration.reviewer_status != "skipped"
            or iteration.review_run is not None
            or iteration.verdict is not None
        ):
            parents["review_started"] = (review, len(current))
    for name, (lower, upper) in parents.items():
        indices = [index for index, event in enumerate(current) if event["event"] == name]
        if len(indices) != 1 or not lower < indices[0] < upper:
            issues.append("scope_gate_trace_parent_order_invalid")
            return


def _validate_recomputed_result(
    repo_path: Path | None,
    result: ScopeGateResult,
    issues: list[str],
    *,
    expected_head_sha: str | None,
    expected_policy_sha256: str | None,
    comparison_base_sha: str | None,
    comparison_paths: tuple[str, ...],
) -> None:
    if repo_path is None:
        return
    try:
        expected = evaluate_scope_gate(
            repo_path,
            ScopeConfig(
                allowed_paths=result.allowed_paths,
                forbidden_paths=result.forbidden_paths,
            ),
            iteration=result.iteration,
            phase=result.phase,
            expected_head_sha=expected_head_sha,
            expected_policy_sha256=expected_policy_sha256,
            comparison_base_sha=comparison_base_sha,
            comparison_paths=comparison_paths,
        )
    except Exception:  # noqa: BLE001 - 无法重算时不信任旧的 scope 结论
        issues.append("scope_gate_recomputation_failed")
        return
    if _result_semantics(expected) != _result_semantics(result):
        issues.append("scope_gate_recomputed_result_mismatch")


def _result_semantics(result: ScopeGateResult) -> tuple[object, ...]:
    return (
        result.status,
        result.phase,
        result.scope_policy_sha256,
        result.expected_head_sha,
        result.current_head_sha,
        result.comparison_base_sha,
        tuple(result.comparison_paths),
        result.workspace_status_sha256,
        result.index_flags_sha256,
        result.changed_paths_sha256,
        tuple(result.allowed_paths),
        tuple(result.forbidden_paths),
        tuple(result.committed_changed_files),
        tuple(result.staged_changed_files),
        tuple(result.unstaged_changed_files),
        tuple(result.untracked_changed_files),
        tuple(result.changed_files),
        tuple(result.unsafe_index_paths),
        tuple(
            (
                violation.code,
                violation.path,
                tuple(violation.matched_patterns),
            )
            for violation in result.violations
        ),
        result.failure_code,
    )


def _violations_payload(violations: list[ScopeGateViolation]) -> list[dict[str, object]]:
    return [violation.model_dump(mode="json") for violation in violations]


def _integrity(
    issues: list[str],
    *,
    evaluated: bool,
    result: ScopeGateResult | None = None,
) -> LoopScopeGateArtifactIntegrity:
    unique_issues = tuple(dict.fromkeys(issues))
    return LoopScopeGateArtifactIntegrity(
        valid=not unique_issues,
        issues=unique_issues,
        evaluated=evaluated,
        result=result if not unique_issues else None,
    )
