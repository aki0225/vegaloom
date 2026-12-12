from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from pydantic import ValidationError

from .agent_change_core import CoreChild
from .agent_worker_evidence import (
    ExecutedWorkerAttempt,
    PreparedWorkerAttempt,
    WorkerClaim,
    decision_label,
    evaluate_worker_claim,
    observation_from_child,
    require_child_quiescent,
    read_acceptance_references,
    write_child_summary,
)
from .agent_plan_scope import (
    evaluate_plan_scope,
    plan_scope_failure,
    write_plan_scope_evidence,
)
from .agent_git_candidate import (
    CandidateCommit,
    freeze_candidate_commit,
    validate_candidate_binding,
)
from .agent_operation import operation_ref
from .agent_contract import AgentObservation
from .agent_run import AgentRun
from .agent_runtime import SupervisorAgentRuntime
from .agent_runtime_support import capture_bound_workspace
from .finish_runtime import FinishRuntime
from .loop_runtime import LoopAutomationRuntime
from .models import LoopAutomationState
from .tracked_workspace import collect_committed_diff
from .worker_checks import contract_symbols
from .workspace_check import capture_review_workspace


@dataclass(frozen=True)
class CandidatePipeline:
    """把 Worker 结果送入 Git Candidate、Core 门禁和 Supervisor 路由。"""

    runtime: SupervisorAgentRuntime
    loop_runtime: LoopAutomationRuntime
    finish_runtime: FinishRuntime
    initialize_core: Callable[
        [PreparedWorkerAttempt, Path, CandidateCommit],
        None,
    ]
    observe_failure: Callable[..., AgentRun]
    event_reporter: Callable[[str], None]
    final_observation_reviewer: (
        Callable[[AgentObservation], AgentObservation] | None
    ) = None

    def reconcile(self, executed: ExecutedWorkerAttempt) -> AgentRun:
        return _AttemptReconciler(self, executed).run()


class _AttemptReconciler:
    def __init__(
        self,
        pipeline: CandidatePipeline,
        executed: ExecutedWorkerAttempt,
    ) -> None:
        self.pipeline = pipeline
        self.executed = executed
        self.prepared = executed.prepared
        self.bound = executed.bound
        self.claim: WorkerClaim | None = None
        self.candidate: CandidateCommit | None = None
        self.candidate_ref: str | None = None
        self.plan_scope_ref: str | None = None
        self.final_plan_scope_ref: str | None = None
        self.child_state: LoopAutomationState | None = None
        self.finish_summary: dict[str, object] | None = None

    def run(self) -> AgentRun:
        failure = self._validate_worker_result()
        if failure is not None:
            return failure
        failure = self._freeze_candidate()
        if failure is not None:
            return failure
        failure = self._run_core()
        if failure is not None:
            return failure
        failure = self._validate_core_result()
        if failure is not None:
            return failure
        return self._publish_observation()

    def _validate_worker_result(self) -> AgentRun | None:
        result = self.executed.result
        scope = evaluate_plan_scope(
            self.prepared.repo,
            self.prepared.plan_scope_baseline,
            expected_head_sha=self.prepared.before.head_sha,
            iteration=self.prepared.attempt_number,
            comparison_base_sha=self.prepared.comparison_base_sha,
            comparison_paths=self.prepared.comparison_paths,
        )
        self.plan_scope_ref = write_plan_scope_evidence(
            self.prepared.run_dir,
            self.executed.operation_id,
            scope,
            stage="post-worker",
        )
        if scope.status == "failed":
            side_effects = (
                self.prepared.external_side_effects
                if result.status == "success"
                else "unknown"
            )
            return self._failure(
                plan_scope_failure(scope),
                external_side_effects=side_effects,
                plan_contradicted=True,
            )
        after_worker = capture_bound_workspace(self.prepared.run_dir)
        if (
            self.prepared.attempt_number > 1
            and not self.prepared.resumed_before_core
            and result.status == "success"
            and after_worker.fingerprint == self.prepared.before.fingerprint
        ):
            return self._failure(
                "repair Worker 未产生新的 Workspace 变化；"
                "不能把上一 attempt 的 Diff 重新记为本次修复证据",
                external_side_effects=self.prepared.external_side_effects,
            )
        if result.status != "success":
            return self._failure(
                result.error or f"Worker 终态为 {result.status}",
                external_side_effects="unknown",
            )
        self.claim, failure_reason = evaluate_worker_claim(result.output)
        if failure_reason is not None:
            return self._failure(
                failure_reason,
                external_side_effects="unknown",
            )
        return None

    def _checked_diff(self) -> str | None:
        checks = self.executed.result.worker_checks
        context = self.prepared.change_context
        lease = self.executed.worker_record.lease
        if not checks or not context:
            return None
        if (
            checks.operation_id != self.executed.operation_id
            or lease.status != "completed" or lease.returncode != 0
            or lease.run_id != self.executed.child_dir.name
            or any(int(case.split(":")[0]) > len(context.contract.acceptance) for case in checks.cases)
        ):
            return None
        snapshot = capture_review_workspace(self.prepared.repo)
        if snapshot.fingerprint != checks.fingerprint:
            return None
        return snapshot.unstaged_diff_sha256

    def _with_checks(self, references: str, checked_diff: str | None) -> str:
        if not checked_diff:
            return references
        checks = self.executed.result.worker_checks
        candidate = self.candidate
        assert checks and candidate and self.prepared.change_context
        diff = collect_committed_diff(
            self.prepared.repo, candidate.parent_sha, ["--binary", "--full-index"],
            comparison_head_sha=candidate.candidate_sha,
        )
        if hashlib.sha256(diff.encode()).hexdigest() != checked_diff:
            return references
        allowed = contract_symbols(self.prepared.change_context.contract)
        mentions = [name for key, name in allowed.items() if key in checks.mentions]
        return json.dumps({
            "project": json.loads(references) if references else [],
            "untrusted_worker_checks": {
                "operation_id": checks.operation_id,
                "source": "codex.commandExecution",
                "observed": "completed_exit_0_debug_marker",
                "partial": checks.partial,
                "assertions": checks.cases,
                **({
                    "static_mentions": mentions,
                    "scope": "仅为整段脚本静态提及的合同符号，不代表实际调用或逐条覆盖。",
                } if mentions else {}),
                "interpretation": (
                    "不可信断言摘要依次列出合同验收序号、场景、比较符与预期值形状，前两项由 Worker 选择。"
                    "project_result 指另一项目调用结果，partial 为 true 表示仅提取部分断言。"
                    "仅观察到工具退出 0 和调试标记，无法证明断言执行或业务通过。请独立判断，缺口仍须披露。"
                ),
            },
        }, ensure_ascii=False)

    def _freeze_candidate(self) -> AgentRun | None:
        context = self.prepared.change_context
        if context is None:
            return None
        assert self.claim is not None
        try:
            supplement = read_acceptance_references(self.prepared, self.claim)
            checked_diff = self._checked_diff()
            self.candidate = freeze_candidate_commit(
                context.worktree,
                expected_parent_sha=self.prepared.before.head_sha,
                contract=context.contract,
                execution_plan=context.execution_plan,
                work_item_id=self.prepared.state.current_work_item or "",
                operation_id=self.executed.operation_id,
            )
            self.bound, self.candidate_ref = self.pipeline.runtime.bind_candidate(
                self.prepared.run_dir.name,
                candidate=self.candidate,
            )
            self.pipeline.initialize_core(
                replace(self.prepared, acceptance_supplement=self._with_checks(supplement, checked_diff)),
                self.executed.child_dir,
                self.candidate,
            )
            if read_acceptance_references(self.prepared, self.claim) != supplement:
                raise ValueError("验收材料在 Candidate 初始化期间发生变化")
        except (OSError, ValueError, RuntimeError) as exc:
            return self._failure(
                f"ChangeRun Candidate 无法进入 Core：{exc}",
                external_side_effects=self.prepared.external_side_effects,
            )
        return None

    def _run_core(self) -> AgentRun | None:
        assert self.claim is not None
        child_dir = self.executed.child_dir
        try:
            child = CoreChild(child_dir, self.prepared.repo, self.pipeline.finish_runtime)
            self.child_state = child.verify(
                self.pipeline.loop_runtime,
                worker_name=self.prepared.worker_name,
                reviewer_name=self.prepared.reviewer_name,
                commands=self.prepared.verification_commands,
            )
            self.finish_summary = child.load_summary()
        except (OSError, ValueError, ValidationError) as exc:
            require_child_quiescent(child_dir)
            return self._failure(
                f"现有 Vega Core 未形成可采用终态：{exc}",
                external_side_effects=self.prepared.external_side_effects,
            )
        return None

    def _validate_core_result(self) -> AgentRun | None:
        assert self.claim is not None
        assert self.child_state is not None
        assert self.finish_summary is not None
        expected_head = (
            self.candidate.candidate_sha
            if self.candidate is not None
            else self.prepared.before.head_sha
        )
        scope = evaluate_plan_scope(
            self.prepared.repo,
            self.prepared.plan_scope_baseline,
            expected_head_sha=expected_head,
            iteration=self.prepared.attempt_number,
            comparison_base_sha=self.prepared.comparison_base_sha,
            comparison_paths=self.prepared.comparison_paths,
        )
        self.final_plan_scope_ref = write_plan_scope_evidence(
            self.prepared.run_dir,
            self.executed.operation_id,
            scope,
            stage="post-core",
        )
        if scope.status == "failed":
            return self._failure(
                f"现有 Core 执行后，{plan_scope_failure(scope)}",
                external_side_effects=self.prepared.external_side_effects,
                plan_contradicted=True,
            )
        return self._validate_candidate_after_core()

    def _validate_candidate_after_core(self) -> AgentRun | None:
        if self.candidate is None:
            return None
        context = self.prepared.change_context
        assert context is not None
        try:
            validate_candidate_binding(
                context.worktree,
                candidate=self.candidate,
                contract=context.contract,
                execution_plan=context.execution_plan,
            )
        except ValueError as exc:
            return self._failure(
                f"Core 执行后 Candidate 已漂移：{exc}",
                external_side_effects=self.prepared.external_side_effects,
            )
        return None

    def _publish_observation(self) -> AgentRun:
        assert self.claim is not None
        assert self.child_state is not None
        assert self.finish_summary is not None
        refs = [
            operation_ref(self.executed.operation_id),
            *self._scope_and_candidate_refs(),
        ]
        summary_ref = write_child_summary(
            self.prepared.run_dir,
            self.prepared.state,
            self.executed.child_dir,
            self.executed.operation_id,
            self.executed.worker_record,
            self.executed.result,
            claim=self.claim,
            child_state=self.child_state,
            finish_summary=self.finish_summary,
        )
        observation = observation_from_child(
            self.prepared.run_dir,
            self.prepared.state,
            self.prepared.plan,
            self.executed.child_dir,
            self.executed.operation_id,
            self.claim,
            self.child_state,
            self.finish_summary,
            evidence_refs=[*refs, summary_ref],
            external_side_effects=self.prepared.external_side_effects,
            change_contract=(self.prepared.change_context.contract if self.prepared.change_context else None),
        )
        if (
            observation.all_work_items_completed
            and self.pipeline.final_observation_reviewer is not None
        ):
            observation = self.pipeline.final_observation_reviewer(observation)
        self.pipeline.event_reporter("Workspace 与现有 Core Artifact 已完成对账")
        routed = self.pipeline.runtime.observe_machine(
            self.prepared.run_dir.name,
            observation,
        )
        self.pipeline.event_reporter(
            f"Supervisor 选择：{decision_label(routed, observation)}"
        )
        routed = self._settle_candidate(routed, observation.work_item_completed)
        if routed.state.phase == "finalizing":
            self.pipeline.event_reporter("正在采用可信 Core Finish 终态")
            routed = self.pipeline.runtime.finalize(routed.run_dir.name)
            self.pipeline.event_reporter("Supervisor 已完成：ready_to_commit")
        return routed

    def _settle_candidate(
        self,
        routed: AgentRun,
        work_item_completed: bool,
    ) -> AgentRun:
        if self.candidate_ref is None:
            return routed
        outcome = None
        if work_item_completed and routed.state.phase in {"ready", "finalizing"}:
            outcome = "accept"
        elif routed.state.phase == "ready" and "repair" in routed.state.allowed_actions:
            outcome = "repair"
        if outcome is None:
            return routed
        routed = self.pipeline.runtime.settle_candidate(
            routed.run_dir.name,
            candidate_ref=self.candidate_ref,
            outcome=outcome,
        )
        if outcome == "repair":
            self.pipeline.event_reporter("失败 Candidate 已还原为待修复 WIP")
        else:
            assert self.candidate is not None
            self.pipeline.event_reporter(
                f"Accepted Checkpoint：{self.candidate.candidate_sha[:12]}"
            )
        return routed

    def _failure(
        self,
        reason: str,
        *,
        external_side_effects: str,
        plan_contradicted: bool = False,
    ) -> AgentRun:
        return self.pipeline.observe_failure(
            self.bound,
            self.executed.child_dir,
            self.executed.operation_id,
            self.executed.worker_record,
            self.executed.result,
            reason=reason,
            external_side_effects=external_side_effects,
            claim=self.claim,
            plan_contradicted=plan_contradicted,
            extra_evidence_refs=self._scope_and_candidate_refs(),
            child_state=self.child_state,
            finish_summary=self.finish_summary,
        )

    def _scope_and_candidate_refs(self) -> list[str]:
        return [
            ref
            for ref in (
                self.plan_scope_ref,
                self.final_plan_scope_ref,
                self.candidate_ref,
            )
            if ref is not None
        ]
