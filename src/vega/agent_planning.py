from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import (
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from .agent_change_contract import (
    ChangeAuthorityEnvelope,
    ChangeSideEffectPolicy,
    ExecutionWorkItem,
    validate_work_item_order,
)
from .agent_contract import AgentCheckpoint, AgentPlan, AgentState, GitOidText, StrictAgentModel, canonical_digest
from .agent_persistence import load_agent_checkpoint
from .git_read import run_git_bytes
from .redaction import assert_not_sensitive_path, redact_text
from .scope_path_matching import path_matches_pattern


MAX_PLANNING_GOAL_CHARS = 16_384
_PLANNING_TEXT_MAX_CHARS = 4000
PlanningGoal = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_PLANNING_GOAL_CHARS),
]
PlanningText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=_PLANNING_TEXT_MAX_CHARS),
]
PlanningShortText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=1000),
]
PlanningCommand = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=1000),
]
PlanningSourceKind = Literal["file", "symbol", "test", "command"]

PLANNING_REQUEST_ARTIFACT = "planning-request.json"
PLANNING_CONTEXT_ARTIFACT = "project-context.md"
PLANNING_PROPOSAL_ARTIFACT = "planning-proposal.json"
PLANNING_REPORT_ARTIFACT = "planning-proposal.md"
PLANNING_PUBLICATION_REFS = (PLANNING_PROPOSAL_ARTIFACT, PLANNING_REPORT_ARTIFACT)


class PlanningSourceRef(StrictAgentModel):
    """Planner 对观察事实给出的可追查来源，不替代当前 Git 或验证证据。"""

    kind: PlanningSourceKind
    path: str | None = None
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    symbol: PlanningShortText | None = None
    command: PlanningCommand | None = None
    summary: PlanningShortText

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str | None) -> str | None:
        return _normalize_repo_path(value) if value is not None else None

    @model_validator(mode="after")
    def validate_shape(self) -> PlanningSourceRef:
        has_lines = self.line_start is not None or self.line_end is not None
        if self.kind in {"file", "symbol", "test"} and self.path is None:
            raise ValueError(f"{self.kind} 引用必须包含仓库相对路径")
        if self.kind == "symbol" and self.symbol is None:
            raise ValueError("symbol 引用必须包含 symbol")
        if self.kind == "command" and self.command is None:
            raise ValueError("command 引用必须包含 command")
        if self.kind != "command" and self.command is not None:
            raise ValueError("只有 command 引用可以包含 command")
        if self.kind == "command" and self.symbol is not None:
            raise ValueError("command 引用不能包含 symbol")
        if has_lines and (
            self.path is None
            or self.line_start is None
            or self.line_end is None
            or self.line_end < self.line_start
        ):
            raise ValueError("行号必须成对出现，且 line_end 不能小于 line_start")
        return self


class PlanningObservedFact(StrictAgentModel):
    statement: PlanningText
    refs: list[PlanningSourceRef] = Field(min_length=1, max_length=12)


class PlanningContractProposal(StrictAgentModel):
    """LLM 提出的合同语义；尚未经过 Contract Compiler，也不能批准。"""

    goal: PlanningText
    acceptance: list[PlanningText] = Field(min_length=1, max_length=32)
    invariants: list[PlanningText] = Field(default_factory=list, max_length=32)
    non_goals: list[PlanningText] = Field(default_factory=list, max_length=32)
    authorized_risk_reviews: list[PlanningShortText] = Field(
        default_factory=list,
        max_length=64,
        description=(
            "兼容字段；Planner 必须返回空数组。"
            "机器风险 ID 由 Contract Compiler 根据仓库策略和候选文件生成。"
        ),
    )
    side_effect_policy: ChangeSideEffectPolicy = Field(
        default_factory=ChangeSideEffectPolicy
    )
    verification_suggestions: list[PlanningCommand] = Field(
        min_length=1,
        max_length=20,
    )
    authority_envelope: ChangeAuthorityEnvelope


class PlanningExecutionPlan(StrictAgentModel):
    work_items: list[ExecutionWorkItem] = Field(min_length=1, max_length=8)
    implementation_strategy: list[PlanningText] = Field(
        default_factory=list,
        max_length=32,
    )
    additional_check_suggestions: list[PlanningCommand] = Field(
        default_factory=list,
        max_length=20,
    )

    @model_validator(mode="after")
    def validate_work_items(self) -> PlanningExecutionPlan:
        validate_work_item_order(self.work_items)
        return self


class PlanningProposal(StrictAgentModel):
    """只读调查的结构化结果；它是待编译输入，不是 Approved Contract。"""

    task_id: PlanningShortText
    proposal_revision: int = Field(
        default=1,
        ge=1,
        description="初始 Proposal 固定为 1；Planning attempt 不是 Proposal revision",
    )
    user_goal: PlanningGoal = Field(
        description="逐字填写提示中的 user_goal 身份值；长目标只填写绑定值"
    )
    source_revision: GitOidText
    observed_facts: list[PlanningObservedFact] = Field(min_length=1, max_length=64)
    hypotheses: list[PlanningText] = Field(default_factory=list, max_length=32)
    unresolved_questions: list[PlanningText] = Field(
        default_factory=list,
        max_length=32,
    )
    contract_proposal: PlanningContractProposal
    execution_plan: PlanningExecutionPlan

    @model_validator(mode="after")
    def validate_proposal(self) -> PlanningProposal:
        envelope = self.contract_proposal.authority_envelope
        for item in self.execution_plan.work_items:
            for path in item.likely_files:
                if any(
                    path_matches_pattern(path, pattern)
                    for pattern in envelope.forbidden_paths
                ):
                    raise ValueError(f"候选路径命中禁止范围：{path}")
                if not any(
                    path_matches_pattern(path, pattern)
                    for pattern in envelope.allowed_paths
                ):
                    raise ValueError(f"候选路径越出建议授权范围：{path}")
        return self


def parse_planning_proposal_output(
    output: str, *, request: PlanningRequest | None = None,
) -> tuple[PlanningProposal, int]:
    """解析 Planner 输出，并丢弃无法验证的单条来源引用。

    Planner 的结构化输出仍是不可信输入。某条可选事实引用损坏时，不应让其余
    已有合法来源的 Proposal 整体失效；这里仅删除坏引用及失去全部来源的事实，
    不补写命令、路径或其他证据。
    """

    payload = json.loads(output)
    if not isinstance(payload, dict):
        return PlanningProposal.model_validate(payload), 0
    binding = planning_goal_binding(request.user_goal) if request is not None else None
    if binding is not None and request is not None:
        if payload.get("user_goal") not in (binding, request.user_goal):
            raise ValueError("Planning Proposal 的用户原始目标绑定不一致")
        payload["user_goal"] = request.user_goal
    raw_facts = payload.get("observed_facts")
    if not isinstance(raw_facts, list):
        return PlanningProposal.model_validate(payload), 0

    normalized_facts: list[object] = []
    dropped_refs = 0
    for fact in raw_facts:
        if not isinstance(fact, dict) or not isinstance(fact.get("refs"), list):
            normalized_facts.append(fact)
            continue
        valid_refs: list[dict[str, object]] = []
        for ref in fact["refs"]:
            try:
                parsed = PlanningSourceRef.model_validate(ref)
            except ValidationError:
                dropped_refs += 1
                continue
            valid_refs.append(parsed.model_dump(mode="json"))
        if valid_refs:
            normalized_fact = dict(fact)
            normalized_fact["refs"] = valid_refs
            normalized_facts.append(normalized_fact)

    normalized = dict(payload)
    normalized["observed_facts"] = normalized_facts
    return PlanningProposal.model_validate(normalized), dropped_refs


class PlanningRequest(StrictAgentModel):
    """自然语言入口冻结的最小任务身份。"""

    task_id: PlanningShortText
    user_goal: PlanningGoal
    source_revision: GitOidText
    project_context_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def planning_goal_binding(user_goal: str) -> str | None:
    if len(user_goal) <= _PLANNING_TEXT_MAX_CHARS:
        return None
    return "sha256:" + hashlib.sha256(user_goal.encode("utf-8")).hexdigest()


def parse_bound_planning_proposal(
    output: str, repo: Path, request: PlanningRequest, report: Callable[[str], None],
) -> PlanningProposal:
    """仅在首次发布前过滤 Planner 输出中的无效可选引用。"""
    proposal, invalid_refs = parse_planning_proposal_output(output, request=request)
    _validate_planning_identity(proposal, request.task_id, request.user_goal, request.source_revision)
    if invalid_refs:
        report(f"Planning Proposal 已忽略 {invalid_refs} 条来源引用（结构无效）")
    facts = []
    dropped_refs = 0
    line_counts: dict[str, int] = {}
    for fact in proposal.observed_facts:
        refs = []
        for ref in fact.refs:
            if ref.kind == "command" and ref.path is not None and ref.line_start is None:
                assert_not_sensitive_path(ref.path)
                ref = ref.model_copy(update={"path": None})
            if _validate_source_ref(repo, request.source_revision, ref, line_counts, omit_out_of_range=True):
                refs.append(ref)
        dropped_refs += len(fact.refs) - len(refs)
        if refs:
            facts.append(fact.model_copy(update={"refs": refs}))
    if dropped_refs:
        report(f"Planning Proposal 已忽略 {dropped_refs} 条来源引用（行号越过固定版本文件范围）")
    if not facts:
        raise ValueError("Planning Proposal 所有事实均失去来源")
    return proposal.model_copy(update={"observed_facts": facts})


def validate_planning_proposal(
    repo: Path,
    proposal: PlanningProposal,
    *,
    task_id: str,
    user_goal: str,
    source_revision: str,
) -> None:
    """把 Proposal 绑定到当前任务与固定 Git revision，并核对路径引用。"""

    _validate_planning_identity(proposal, task_id, user_goal, source_revision)
    line_counts: dict[str, int] = {}
    for fact in proposal.observed_facts:
        for ref in fact.refs:
            _validate_source_ref(repo, source_revision, ref, line_counts)


def _validate_planning_identity(
    proposal: PlanningProposal, task_id: str, user_goal: str, source_revision: str,
) -> None:
    if proposal.task_id != task_id:
        raise ValueError("Planning Proposal 绑定了其他 task_id")
    if proposal.user_goal != user_goal:
        raise ValueError("Planning Proposal 改写了用户原始目标")
    if proposal.source_revision.lower() != source_revision.lower():
        raise ValueError("Planning Proposal 的 source_revision 已漂移")


def planning_checkpoint_matches(state: AgentState, checkpoint: AgentCheckpoint) -> bool:
    return (
        state.run_kind == "change"
        and state.contract_revision is None
        and checkpoint.run_id == state.run_id
        and checkpoint.checkpoint_id == state.latest_checkpoint_id
        and checkpoint.phase == state.phase
        and checkpoint.current_work_item == state.current_work_item
        and checkpoint.workspace_fingerprint == state.workspace_fingerprint
        and checkpoint.state_version + 1 == state.state_version
    )


def planning_checkpoint_digest(
    state: AgentState, checkpoint: AgentCheckpoint | None,
) -> str | None:
    if (
        checkpoint is not None
        and planning_checkpoint_matches(state, checkpoint)
        and (checkpoint.phase, checkpoint.status)
        in {("planning", "safe"), ("needs_human", "blocked"), ("stopped", "safe")}
        and all(ref in checkpoint.evidence_refs for ref in PLANNING_PUBLICATION_REFS)
    ):
        return checkpoint.planning_proposal_digest
    return None


def read_bound_planning_proposal(run_dir: Path, digest: str) -> PlanningProposal:
    try:
        payload = json.loads((run_dir / PLANNING_PROPOSAL_ARTIFACT).read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError("Planning Proposal 无法读取") from exc
    if not isinstance(payload, dict) or canonical_digest(payload) != digest:
        raise ValueError("Planning Proposal 内容摘要不一致")
    return PlanningProposal.model_validate(payload)


def validate_published_planning_proposal(
    run_dir: Path,
    repo: Path,
    state: AgentState,
    plan: AgentPlan,
    request: PlanningRequest,
) -> tuple[PlanningProposal, AgentCheckpoint]:
    """对照已发布的 Checkpoint 核对提案内容与展示报告。"""

    if state.latest_checkpoint_id is None:
        raise ValueError("Planning Proposal 缺少发布 Checkpoint")
    checkpoint = load_agent_checkpoint(
        run_dir / "checkpoints" / f"{state.latest_checkpoint_id}.json"
    )
    if checkpoint.planning_proposal_digest is None:
        raise ValueError("已发布 Planning Proposal 缺少内容摘要")
    expected_digest = planning_checkpoint_digest(state, checkpoint)
    if expected_digest is None or request.task_id != state.task_id or plan.user_goal != request.user_goal:
        raise ValueError("Planning Proposal 发布绑定不完整")
    proposal = read_bound_planning_proposal(run_dir, expected_digest)
    try:
        report = (run_dir / PLANNING_REPORT_ARTIFACT).read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError("已发布 Planning Proposal 报告无法读取") from exc
    validate_planning_proposal(
        repo,
        proposal,
        task_id=request.task_id,
        user_goal=request.user_goal,
        source_revision=request.source_revision,
    )
    rendered = redact_text(render_planning_proposal(proposal))
    # 兼容 Windows 写入对原有 CRLF 中 LF 的再次转换。
    if (
        report.replace("\r\n", "\n") != rendered.replace("\r\n", "\n")
        and report != rendered.replace("\n", "\r\n")
    ):
        raise ValueError("Planning Proposal 报告与结构化 Artifact 不一致")
    if (
        plan.observed_facts != [fact.statement for fact in proposal.observed_facts]
        or plan.hypotheses != proposal.hypotheses
        or plan.unresolved_decisions
        != [
            *proposal.unresolved_questions,
            "Planning Proposal 尚未经过 Contract Compiler",
        ]
    ):
        raise ValueError("Planning Proposal 发布绑定不完整")
    return proposal, checkpoint


def render_planning_proposal(proposal: PlanningProposal) -> str:
    lines = [
        "# Planning Proposal",
        "",
        f"- Task：`{proposal.task_id}`",
        f"- Revision：`{proposal.source_revision}`",
        f"- 原始目标：{proposal.user_goal}",
        f"- 建议合同目标：{proposal.contract_proposal.goal}",
        "",
        "## 已确认事实",
        "",
    ]
    for fact in proposal.observed_facts:
        lines.append(f"- {fact.statement}")
        lines.extend(f"  - {_render_source_ref(ref)}" for ref in fact.refs)
    lines.extend(["", "## 根因假设", ""])
    lines.extend(f"- {value}" for value in proposal.hypotheses or ["无"])
    lines.extend(["", "## 未决问题", ""])
    lines.extend(f"- {value}" for value in proposal.unresolved_questions or ["无"])
    lines.extend(["", "## 建议范围", ""])
    envelope = proposal.contract_proposal.authority_envelope
    lines.append(f"- 允许：{json.dumps(envelope.allowed_paths, ensure_ascii=False)}")
    lines.append(f"- 禁止：{json.dumps(envelope.forbidden_paths, ensure_ascii=False)}")
    lines.extend(["", "## 建议验证", ""])
    lines.extend(
        f"- `{value}`"
        for value in proposal.contract_proposal.verification_suggestions
    )
    lines.extend(["", "## Work Items", ""])
    for item in proposal.execution_plan.work_items:
        lines.append(f"- `{item.work_item_id}`：{item.objective}")
    lines.extend(
        [
            "",
            "> 这是待编译的只读调查结果，不是 Approved Contract，不能启动 Worker。",
            "",
        ]
    )
    return "\n".join(lines)


def _validate_source_ref(
    repo: Path,
    source_revision: str,
    ref: PlanningSourceRef,
    line_counts: dict[str, int],
    *,
    omit_out_of_range: bool = False,
) -> bool:
    if ref.path is None:
        return True
    if ref.path not in line_counts:
        assert_not_sensitive_path(ref.path)
        try:
            payload = run_git_bytes(repo, ["git", "show", f"{source_revision}:{ref.path}"])
        except RuntimeError as exc:
            raise ValueError(f"Planning 引用在 source revision 中不存在：{ref.path}") from exc
        line_counts[ref.path] = len(payload.splitlines())
    # 保留已发布提案对空文件首行的原有校验口径。
    line_count = line_counts[ref.path] if omit_out_of_range else max(1, line_counts[ref.path])
    if ref.line_start is not None and (ref.line_end is None or ref.line_end > line_count):
        if omit_out_of_range:
            return False
        raise ValueError(
            f"Planning 引用行号越过文件范围：{ref.path}:{ref.line_start}-{ref.line_end}"
        )
    return True


def _normalize_repo_path(value: str) -> str:
    normalized = value.strip().replace("\\", "/")
    path = PurePosixPath(normalized)
    if (
        not normalized
        or path.is_absolute()
        or normalized.startswith("//")
        or any(part in {"", ".", ".."} for part in path.parts)
        or (len(normalized) >= 2 and normalized[1] == ":")
    ):
        raise ValueError(f"路径必须是仓库相对路径：{value}")
    return path.as_posix()


def _render_source_ref(ref: PlanningSourceRef) -> str:
    location = ref.path or ref.command or ref.kind
    if ref.line_start is not None:
        location += f":{ref.line_start}-{ref.line_end}"
    if ref.symbol is not None:
        location += f" / {ref.symbol}"
    return f"`{location}`：{ref.summary}"
