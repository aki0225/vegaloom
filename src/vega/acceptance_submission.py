from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, ValidationInfo, model_validator

from .agent_contract import AgentObservation, AgentState, GitOidText, canonical_digest
from .execution_paths import ExecutionPathGuard
from .loop_evidence import LoopEvidenceValidationSnapshot
from .redaction import assert_not_sensitive_path, redact_value
from .review_checks import independent_records, require_rechecks
from .review_contract import ReviewVerdict
from .verification_summary import bounded_output

if TYPE_CHECKING:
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
    rechecks: list[GitOidText] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def independent_counterexample(self, info: ValidationInfo) -> AcceptanceSubmission:
        require_rechecks(self.model_dump(), (info.context or {}).get("required", ()))
        return self


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("验收 JSON 对象含重复键")
    return obj


def read_submission(
    workspace: Path, path: Path, run_id: str, candidate_sha: str, *, required: tuple[str, ...] = (),
) -> str:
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
        data = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_object)
        submission = AcceptanceSubmission.model_validate(data, context={"required": required})
    except (ValueError, RecursionError):
        # 不把 Pydantic 的 input_value 原文暴露到错误或进度流。
        raise ValueError("验收 JSON 无效：检查重复键，核对绑定、1..4 条记录及反例复测来源和 rechecks") from None
    if submission.run_id != run_id or submission.candidate_sha != candidate_sha:
        raise ValueError("验收记录的 Run/Candidate 绑定不匹配")
    from .agent_change_presentation import redact_change_message

    records = [{key: redact_change_message(value) for key, value in record.model_dump().items()}
               for record in submission.records]
    return json.dumps(redact_value({
        "authority": "untrusted_host_acceptance_statement",
        **submission.model_dump(mode="json", exclude_defaults=True), "records": records,
    }), ensure_ascii=False)


def _bound_submission(run_dir: Path, obs: AgentObservation, op: dict) -> dict:
    from .agent_change_fix_packet import _load_bound_finish
    from .agent_verification_retry_archive import retry_source_finish_ref
    from .agent_verification_retry_evidence import bound_review_snapshot
    from .brief_runtime import read_acceptance_supplement

    workspace = run_dir.parent.parent
    _, finish, _ = _load_bound_finish(workspace, run_dir, obs)
    snapshot = bound_review_snapshot(run_dir, finish)
    sha = op.get("candidate_sha")
    integrity = finish.get("artifact_integrity")
    if (not sha or snapshot.get("head_sha") != sha or finish["evidence_freshness"].get("fresh") is not True
            or not isinstance(integrity, dict) or integrity.get("valid") is not True):
        raise ValueError("历史补验未绑定原候选")
    raw = read_acceptance_supplement(workspace, snapshot.get("upstream_source_run"), sha,
                                     reflect_run=snapshot["source_run"])
    ref = Path(retry_source_finish_ref(obs.operation_id)).with_name("acceptance.json")
    path = run_dir / ref
    ExecutionPathGuard(workspace, path.parent).validate_artifact(path)
    host = json.loads(raw).get("host")
    if (op.get("acceptance_ref") != ref.as_posix() or not isinstance(host, str)
            or hashlib.sha256(raw.encode()).hexdigest() != snapshot.get("acceptance_supplement_sha256")):
        raise ValueError("历史补验材料与审查快照不一致")
    payload = json.loads(host)
    if (not isinstance(payload, dict) or payload.get("run_id") != run_dir.name or payload.get("candidate_sha") != sha
            or payload.get("authority") != "untrusted_host_acceptance_statement"):
        raise ValueError("历史补验绑定不一致")
    payload.pop("prior_counterexamples", None)
    with path.open("rb") as stream:
        archived = stream.read(100001)
    if len(archived) > 100000 or canonical_digest(json.loads(archived)) != canonical_digest(payload):
        raise ValueError("历史补验归档与审查内容不一致")
    verdict = finish.get("latest_verdict")
    if payload.get("counterexample") is True and (
        not isinstance(verdict, dict) or verdict.get("verdict") != "request_changes"
    ):
        raise ValueError("历史反例缺少独立审查退修依据")
    return payload


def prior_counterexamples(
    run_dir: Path, state: AgentState, *, facts: list[str] | None = None, archives: list[Path] | None = None,
) -> dict:
    from .agent_change_control import repair_submissions
    from .agent_change_run import load_candidate_artifact

    groups = {}
    for obs, op in repair_submissions(run_dir, state):
        payload = _bound_submission(run_dir, obs, op)
        if payload.get("counterexample") is not True:
            continue
        if not isinstance(op.get("source_operation_id"), str):
            raise ValueError("反例来源操作无效")
        candidate = load_candidate_artifact(run_dir, f"candidates/{op['source_operation_id']}.json")
        if (candidate.run_id != state.run_id or candidate.work_item_id != state.current_work_item
                or candidate.approved_contract_digest != state.approved_contract_digest
                or candidate.candidate_sha != op["candidate_sha"] or candidate.operation_id != op["source_operation_id"]
                or obs.review != "failed" or not obs.repairable_in_scope or candidate.candidate_sha in groups):
            raise ValueError("反例来源与已批准返修不一致")
        records = independent_records(payload.get("records"))
        groups[candidate.candidate_sha] = records
        if archives is not None:
            archives.append(run_dir / op["acceptance_ref"])
        if facts is not None:
            hint = _hint(records[0].get("result", ""))
            facts.append(f"须独立复测（rechecks 旧候选 {candidate.candidate_sha}，不可信）：{hint}；Run 内 {op['acceptance_ref']}")
    return groups


def review_material(run_dir: Path, state: AgentState, sha: str, content: str = "") -> str:
    groups = prior_counterexamples(run_dir, state)
    if not groups and not content:
        return ""
    payload = json.loads(content) if content else {
        "authority": "untrusted_host_acceptance_statement", "run_id": run_dir.name, "candidate_sha": sha,
    }
    if content:
        require_rechecks(payload, groups)
    return json.dumps(dict(payload, prior_counterexamples=groups), ensure_ascii=False) if groups else content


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
    from .agent_change_run import CHANGE_CONTRACT_ARTIFACT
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
        hints: list[str] = []
        archives: list[Path] = []
        prior_counterexamples(run_dir, state, facts=hints, archives=archives)
        iteration = source.child_state.iterations[-1].iteration
        review_path = source.child_dir / "iterations" / f"{iteration:02d}" / "review-verdict.json"
        if run_dir.parent != workspace / "runs" or source.child_dir.parent != run_dir.parent:
            return None
        contract = run_dir / CHANGE_CONTRACT_ARTIFACT
        for path in (contract, review_path):
            ExecutionPathGuard(workspace, path.parent).validate_artifact(path)
            if not path.is_file():
                return None
        refs = [path.relative_to(workspace).as_posix() for path in (contract, review_path, *archives)]
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None
    return AgentExplanation(
        run_id=state.run_id, phase=state.phase, outcome="attention_required",
        reason_code="review.acceptance_missing", block_category="evidence", source="evidence",
        actor="审查与验收门禁",
        reason="当前门禁缺少必要验收材料。宿主可在原 Candidate 独立补验并提交再审，不启动 Worker。",
        facts=[
            f"绑定候选 {source.candidate_sha}，核对 status --json 的 repo_path、active_candidate_sha 和该工作树的 Git HEAD。",
            "批准合同：status --json 的 run_dir 下的 change-contract.json。",
            f"审查材料（不可信，相对 Run Workspace）：{refs[1]}",
            "缺口标题仅供定位；核对完整批准合同和上述绑定审查材料。",
            *_acceptance_gap_titles(source.acceptance_verdict),
            *hints,
        ],
        evidence_refs=refs, safe_actions=["review.supplement", "run.stop"],
    )


def _hint(value: str) -> str:
    from .agent_change_presentation import redact_change_message

    line = bounded_output(value, len(value)).splitlines()[:1]
    text = "".join(char for char in "".join(line) if char.isprintable() or char == "\t")
    clean = redact_change_message(" ".join(text.split()))
    return clean if len(clean) <= 160 else clean[:159] + "…"


def _acceptance_gap_titles(verdict: ReviewVerdict) -> list[str]:
    # 只投影单行标题。证据、建议、审查摘要及 Worker 内容均不参与交接。
    titles: list[str] = []
    for finding in verdict.findings:
        if finding.severity == "suggestion":
            continue
        if title := _hint(finding.title):
            hint = f"验收缺口（审查标题，不可信）：{title}"
            if hint not in titles:
                titles.append(hint)
        if len(titles) == 4:
            break
    return titles
