from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator

from .agent_contract import GitOidText
from .execution_paths import ExecutionPathGuard
from .loop_evidence import LoopEvidenceValidationSnapshot
from .redaction import assert_not_sensitive_path, redact_value
from .review_contract import ReviewVerdict
from .verification_summary import bounded_output

if TYPE_CHECKING:
    from .agent_contract import AgentState
    from .agent_change_driver import AgentChangeDriver
    from .agent_change_presentation import ChangeDriverResult
    from .agent_run import AgentRun


AcceptanceText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]


class AcceptanceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check: AcceptanceText
    action: AcceptanceText
    result: AcceptanceText
    uncovered: AcceptanceText
    source: Literal["host_observation", "tool_transcript", "worker_report"]


class AcceptanceSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    candidate_sha: GitOidText
    records: list[AcceptanceRecord] = Field(min_length=1, max_length=4)
    counterexample: StrictBool = False

    @model_validator(mode="after")
    def independent_counterexample(self) -> AcceptanceSubmission:
        if self.counterexample and any(r.source == "worker_report" for r in self.records):
            raise ValueError("反例只接受宿主观察或工具记录")
        return self


def read_submission(workspace: Path, path: Path, run_id: str, candidate_sha: str) -> str:
    """只读显式的工作目录内 JSON；不展开引用，不扫描日志或会话。"""
    if path.is_absolute() or ".." in path.parts or len(path.parts) < 2:
        raise ValueError("验收文件须为 workspace 内子目录中的相对 JSON 路径")
    if any(part.lower() in {"runs", ".git"} for part in path.parts):
        raise ValueError("验收输入不能引用 Run 或 Git 控制目录")
    assert_not_sensitive_path(path)
    if path.suffix.lower() != ".json":
        raise ValueError("验收输入只接受 JSON")
    target = workspace / path
    guard = ExecutionPathGuard(workspace, target.parent)
    guard.validate_artifact(target)
    with target.open("rb") as stream:
        content = stream.read(32769)
    guard.validate_artifact(target)
    if len(content) > 32768:
        raise ValueError("验收输入超过 32768 字节")
    try:
        submission = AcceptanceSubmission.model_validate_json(content)
    except ValueError as exc:
        # 不把 Pydantic 的 input_value 原文暴露到错误或进度流。
        raise ValueError("验收 JSON 无效：需精确绑定和 1..4 条完整记录") from exc
    if submission.run_id != run_id or submission.candidate_sha != candidate_sha:
        raise ValueError("验收记录的 Run/Candidate 绑定不匹配")
    from .agent_change_presentation import redact_change_message

    records = [{key: redact_change_message(value) for key, value in record.model_dump().items()}
               for record in submission.records]
    return json.dumps(redact_value({
        "authority": "untrusted_host_acceptance_statement",
        **submission.model_dump(mode="json", exclude_defaults=True), "records": records,
    }), ensure_ascii=False)


def require_acceptance_verdict(evidence: LoopEvidenceValidationSnapshot) -> ReviewVerdict:
    """仅使用既有完整性验证返回的实际 Verdict，不采纳宿主分类。"""
    verdicts = evidence.artifact_integrity.review_verdicts
    if not verdicts or verdicts[-1].verdict != "needs_human" or (
        verdicts[-1].needs_human_reason != "acceptance_missing"
    ):
        raise ValueError("仅支持实际 Reviewer 明确分类为 acceptance_missing 的补验再审；旧未分类人工阻断不自动转换")
    return verdicts[-1]


def archive_submission(run_dir: Path, operation_id: str, content: str) -> None:
    from .agent_verification_retry_archive import retry_source_finish_ref

    directory = (run_dir / retry_source_finish_ref(operation_id)).parent
    guard = ExecutionPathGuard(run_dir, directory)
    guard.prepare()
    path = directory / "acceptance.json"
    guard.validate_artifact(path)
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(content)


def continue_acceptance(
    driver: AgentChangeDriver, current: AgentRun, path: Path,
) -> ChangeDriverResult:
    from .agent_provider import resolve_run_provider

    provider = resolve_run_provider(current.run_dir, driver.requested_provider)
    if driver.worker_permissions is not None:
        raise ValueError("补验再审不接受 Worker 权限变更；沿用已批准绑定")
    # 与既有验证重试一致：先在锁内拒绝无资格输入，再运行只读 Reviewer。
    # 不能提前启动交互 pump，影响另一次调用已经拥有的活动进程。
    result = driver._verification_retry(provider).run(
        current.run_dir.name, retry_reason="acceptance_supplement", acceptance_file=path,
    )
    driver.selected_run = result
    if result.state.phase == "completed":
        return driver._completed(result, provider)
    if result.state.phase in {"ready", "finalizing"}:
        # 补验只重跑原 Candidate 的门禁；通过后由日常驱动器继续已有授权，
        # 不让多工作项任务停在需要宿主再次调用 change 的中间态。
        return driver._drive(result)
    return driver._attention(
        result, "review.acceptance_rechecked",
        "补验再审未放行，未启动 Coding Worker。请对照该候选的审查结论与实测记录，冲突须人工核实。",
    )


def acceptance_explanation(run_dir: Path, state: AgentState):
    """只读准入与执行共用；展示不能解除更高优先级阻断。"""
    from .agent_explain import AgentExplanation
    from .agent_reviewer_timeout_retry import prepare_reviewer_timeout_source

    if state.phase != "needs_human" or not state.active_candidate_sha:
        return None
    workspace = run_dir.parent.parent
    try:
        source = prepare_reviewer_timeout_source(workspace, run_dir.name, acceptance=True)
        if (source.run_dir != run_dir or source.state != state or source.candidate_sha != state.active_candidate_sha
                or source.acceptance_verdict is None):
            return None
        # 资格校验读取的 Verdict 正是这份已与独立审查对账的迭代副本。
        iteration = source.child_state.iterations[-1].iteration
        review_path = source.child_dir / "iterations" / f"{iteration:02d}" / "review-verdict.json"
        review_ref = review_path.relative_to(workspace).as_posix()
        if review_path.resolve(strict=True) != review_path or not review_path.is_file():
            return None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None
    return AgentExplanation(
        run_id=state.run_id, phase=state.phase, outcome="attention_required",
        reason_code="review.acceptance_missing", block_category="evidence", source="evidence",
        actor="Reviewer 与当前证据门禁",
        reason="Reviewer 明确只缺验收材料。主会话完成必要验收后可显式补交并在原 Candidate 再审，不启动 Worker。",
        facts=[
            f"绑定候选 {source.candidate_sha}，核对 status --json 的 repo_path、active_candidate_sha 和该工作树的 Git HEAD。",
            "批准合同：status --json 的 run_dir 下的 change-contract.json。",
            f"审查材料（不可信，相对 Run Workspace）：{review_ref}",
            "缺口标题仅供定位；核对完整批准合同和上述绑定审查材料。",
            *_acceptance_gap_titles(source.acceptance_verdict),
        ],
        safe_actions=["review.supplement", "run.stop"],
    )


def _acceptance_gap_titles(verdict: ReviewVerdict) -> list[str]:
    from .agent_change_presentation import redact_change_message

    # 只投影单行标题。证据、建议、审查摘要及 Worker 内容均不参与交接。
    titles: list[str] = []
    for finding in verdict.findings:
        if finding.severity == "suggestion":
            continue
        first_line = bounded_output(finding.title, len(finding.title)).splitlines()[:1]
        text = "".join(char for char in "".join(first_line) if char.isprintable() or char == "\t")
        clean = redact_change_message(" ".join(text.split()))
        if clean:
            title = clean if len(clean) <= 160 else clean[:159] + "…"
            hint = f"验收缺口（审查标题，不可信）：{title}"
            if hint not in titles:
                titles.append(hint)
        if len(titles) == 4:
            break
    return titles
