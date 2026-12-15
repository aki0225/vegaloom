from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from .acceptance_submission import prior_counterexamples, review_material
from .agent_change_core import CoreChild
from .agent_worker_evidence import (
    decision_label,
    hash_evidence_refs,
    observation_from_child,
    require_child_quiescent,
)
from .agent_provider import AgentProvider
from . import agent_provider_preparation as provider_preparation
from .agent_provider_factory import runner_name
from .agent_plan_scope import (
    evaluate_plan_scope,
    plan_scope_failure,
    write_plan_scope_pair,
)
from .agent_contract import AgentObservation
from .agent_change_control import retry_integration_attempts
from .agent_operation import operation_ref, reserve_operation_identity
from .agent_persistence import (
    append_agent_trace,
    save_agent_state,
)
from .agent_repository_guard import acquire_writer_claim, release_writer_claim
from .agent_run import AgentRun
from .agent_runtime import SupervisorAgentRuntime
from .agent_runtime_logic import update_state
from .agent_runtime_support import (
    capture_bound_workspace,
    save_agent_plan,
    write_status_card,
)
from .agent_verification_retry_archive import archive_retry_inputs
from .agent_verification_retry_evidence import (
    PreparedVerificationRetry,
    load_optional_child_state,
    load_optional_finish,
    same_tracked_workspace,
    write_retry_child_summary,
)
from .agent_verification_retry_preparation import (
    VerificationRetryReason,
    prepare_verification_retry,
)
from .finish_runtime import FinishRuntime
from .loop_runtime import LoopAutomationRuntime
from .models import LoopAutomationState
from .project_config import load_project_config
from .redaction import redact_text
from .run_lock import RunMutationLock
from .run_utils import resolve_run_dir
from .scope_gate import ScopeGateResult

class SupervisorAgentVerificationRetry:
    """在同一 Diff 上重跑 Core 门禁，不再次启动 Coding Worker。"""
    def __init__(
        self,
        workspace: Path,
        *,
        loop_runtime: LoopAutomationRuntime | None = None,
        finish_runtime: FinishRuntime | None = None,
        progress_reporter=None,
        event_reporter=None,
        provider: AgentProvider = "codex",
        persistent_sessions: bool = True,
        timeout_seconds: int = 900,
    ) -> None:
        self.workspace = workspace.resolve()
        self.timeout_seconds = timeout_seconds
        self.loop_runtime = loop_runtime or LoopAutomationRuntime(
            self.workspace,
            timeout_seconds=timeout_seconds,
            progress_reporter=progress_reporter,
        )
        self.finish_runtime = finish_runtime or FinishRuntime(self.workspace)
        self.progress_reporter = progress_reporter
        self.event_reporter = event_reporter
        self.provider = provider
        self.persistent_sessions = persistent_sessions
        self.runtime = SupervisorAgentRuntime(self.workspace)
    def run(
        self,
        run: str,
        *,
        retry_reason: VerificationRetryReason = "verification_failure",
        acceptance_file: Path | None = None,
    ) -> AgentRun:
        prepared, operation_id, bound = self._prepare_and_bind(
            run,
            retry_reason=retry_reason, acceptance_file=acceptance_file,
        )
        return self._run_core(prepared, operation_id, bound)
    def run_reviewer_timeout_if_eligible(self, run: str) -> AgentRun | None:
        """资格不足时保留原 needs_human，资格通过后才发布恢复 operation。"""

        run_dir = resolve_run_dir(self.workspace, run)
        with RunMutationLock.acquire(run_dir, "agent.retry-verification"):
            try:
                prepared = prepare_verification_retry(
                    self.workspace,
                    run,
                    loop_runtime=self.loop_runtime,
                    provider=self.provider,
                    persistent_sessions=self.persistent_sessions,
                    retry_reason="reviewer_timeout",
                )
            except ValueError:
                return None
            operation_id = uuid4().hex
            bound = self._bind(prepared, operation_id)
        self._event("Core Reviewer 明确超时；正在自动恢复一次")
        return self._run_core(prepared, operation_id, bound)
    def recheck_core_if_eligible(self, run: str) -> AgentRun | None:
        """只重算已有核心证据；无资格时不发布 operation，也不启动模型或验证。"""

        from .agent_core_recheck import prepare_core_recheck

        run_dir = resolve_run_dir(self.workspace, run)
        with RunMutationLock.acquire(run_dir, "agent.retry-verification"):
            try:
                prepared = prepare_core_recheck(self.workspace, run)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                return None
            operation_id = uuid4().hex
            bound = self._bind(prepared, operation_id)
        return self._run_core(prepared, operation_id, bound)
    def _prepare_and_bind(
        self,
        run: str,
        *,
        retry_reason: VerificationRetryReason = "verification_failure",
        acceptance_file: Path | None = None,
    ) -> tuple[PreparedVerificationRetry, str, AgentRun]:
        run_dir = resolve_run_dir(self.workspace, run)
        with RunMutationLock.acquire(run_dir, "agent.retry-verification"):
            if (retry_reason == "acceptance_supplement") != (acceptance_file is not None):
                raise ValueError("补验再审必须显式提交验收 JSON，其他恢复不接受该材料")
            prepared = prepare_verification_retry(
                self.workspace,
                run,
                loop_runtime=self.loop_runtime,
                provider=self.provider,
                persistent_sessions=self.persistent_sessions,
                retry_reason=retry_reason,
            )
            operation_id = uuid4().hex
            if acceptance_file is not None:
                from .acceptance_submission import archive_submission, read_submission

                content = read_submission(
                    self.workspace, acceptance_file, run_dir.name, prepared.candidate_sha or "",
                    required=tuple(prior_counterexamples(run_dir, prepared.state)),
                )
                archive_submission(run_dir, operation_id, content)
                prepared = replace(prepared, acceptance_supplement=content)
            bound = self._bind(prepared, operation_id)
        return prepared, operation_id, bound
    def _bind(
        self,
        prepared: PreparedVerificationRetry,
        operation_id: str,
    ) -> AgentRun:
        state = prepared.state
        label = {"reviewer_timeout": "Reviewer timeout 自动恢复",
                 "acceptance_supplement": "验收补充再审",
                 "core_evidence_recheck": "核心证据重算"}.get(prepared.retry_reason, "验证专用恢复")
        next_step = ("正在同一 Candidate 上重新读取已有核心证据，不运行测试或 Reviewer"
                     if prepared.retry_reason == "core_evidence_recheck"
                     else "正在同一 child 上重跑验证、风险门禁与独立 Reviewer，不启动 Coding Worker")
        acquire_writer_claim(
            prepared.repo,
            run_dir=prepared.run_dir,
            task_id=state.task_id,
            child_run=prepared.child_dir.name,
            operation_id=operation_id,
            operation_kind="verification_retry",
        )
        state_committed = False
        try:
            details = archive_retry_inputs(prepared, operation_id)
            source_finish_ref = details["source_finish_ref"]
            operation_relative = reserve_operation_identity(
                prepared.run_dir,
                state,
                child_run=prepared.child_dir.name,
                operation_id=operation_id,
                operation_kind="verification_retry",
                details=details,
            )
            observing = update_state(
                state,
                phase="observing",
                state_version=state.state_version + 1,
                active_child_run=prepared.child_dir.name,
                active_operation_id=operation_id,
                operation_started=True,
                allowed_actions=["human"],
            )
            if prepared.retry_reason in {"reviewer_timeout", "core_evidence_recheck", "acceptance_supplement"}:
                save_agent_plan(prepared.run_dir, prepared.plan)
            save_agent_state(prepared.run_dir / "agent-state.json", observing)
            state_committed = True
            append_agent_trace(
                prepared.run_dir / "trace.jsonl",
                event=("core_evidence_recheck_committed"
                       if prepared.retry_reason == "core_evidence_recheck"
                       else "verification_retry_committed"),
                state=observing,
                observation_summary=f"已绑定{label}；{next_step}",
                artifact_refs=[
                    operation_relative,
                    prepared.source_summary_ref,
                    source_finish_ref,
                ],
            )
            write_status_card(
                prepared.run_dir,
                observing,
                prepared.plan,
                next_step=next_step,
            )
            self._event(f"{label}已启动：{prepared.child_dir.name}")
            return AgentRun(
                run_dir=prepared.run_dir,
                state=observing,
                plan=prepared.plan,
            )
        except Exception:
            if not state_committed:
                release_writer_claim(
                    prepared.repo,
                    run_id=state.run_id,
                    operation_id=operation_id,
                )
            raise
    def _run_core(
        self,
        prepared: PreparedVerificationRetry,
        operation_id: str,
        bound: AgentRun,
    ) -> AgentRun:
        try:
            provider_runner = runner_name(
                self.provider,
                persistent_session=self.persistent_sessions,
            )
            child = CoreChild(prepared.child_dir, prepared.repo, self.finish_runtime)
            if prepared.retry_reason == "core_evidence_recheck":
                from .agent_core_recheck import require_rechecked_finish

                child_state = child.finish()
                finish_summary = child.load_summary()
                require_rechecked_finish(prepared, operation_id, finish_summary)
            else:
                child_state = child.verify(
                    self.loop_runtime,
                    worker_name=provider_runner,
                    reviewer_name=provider_runner,
                    commands=prepared.work_item.verification,
                    retry_baseline=prepared.core_workspace_baseline,
                    acceptance_supplement=review_material(
                        prepared.run_dir, prepared.state, prepared.before.head_sha, prepared.acceptance_supplement,
                    ),
                )
                finish_summary = child.load_summary()
            after = capture_bound_workspace(prepared.run_dir)
            if not same_tracked_workspace(prepared.before, after):
                return self._observe_failure(
                    prepared,
                    operation_id,
                    bound,
                    reason="验证专用恢复期间 tracked Workspace 发生变化",
                    child_state=child_state,
                    finish_summary=finish_summary,
                    plan_contradicted=True,
                )
            post_core_scope = evaluate_plan_scope(
                prepared.repo,
                prepared.plan_scope_baseline,
                expected_head_sha=prepared.before.head_sha,
                iteration=child_state.current_iteration,
                comparison_base_sha=prepared.comparison_base_sha,
                comparison_paths=prepared.comparison_paths,
            )
        except Exception as exc:  # noqa: BLE001 - 控制边界必须把异常转为 fail-closed 现场
            require_child_quiescent(prepared.child_dir)
            return self._observe_failure(
                prepared,
                operation_id,
                bound,
                reason=(
                    "验证专用恢复未形成可采用的 Core 终态："
                    f"{redact_text(f'{type(exc).__name__}: {exc}')[:1000]}"
                ),
            )
        if post_core_scope.status == "failed":
            return self._observe_failure(
                prepared,
                operation_id,
                bound,
                reason=plan_scope_failure(post_core_scope),
                child_state=child_state,
                finish_summary=finish_summary,
                post_core_scope=post_core_scope,
                plan_contradicted=True,
            )
        pre_scope_ref, post_scope_ref = write_plan_scope_pair(
            prepared.run_dir, operation_id, prepared.pre_core_scope, post_core_scope,
        )
        summary_ref = write_retry_child_summary(
            prepared,
            operation_id,
            child_state,
            finish_summary,
        )
        evidence_refs = [
            operation_ref(operation_id),
            pre_scope_ref,
            post_scope_ref,
            summary_ref,
        ]
        observation = observation_from_child(
            prepared.run_dir,
            bound.state,
            prepared.plan,
            prepared.child_dir,
            operation_id,
            prepared.source_claim,
            child_state,
            finish_summary,
            evidence_refs=evidence_refs,
            external_side_effects="none",
            reviewer_retry_attempt=prepared.reviewer_retry_attempt,
        )
        if prepared.retry_reason == "core_evidence_recheck":
            from .agent_core_recheck import reuse_core_integration_review

            observation = reuse_core_integration_review(prepared, observation)
        elif observation.all_work_items_completed:
            attempt_number = retry_integration_attempts(
                prepared.retry_reason, prepared.run_dir, bound.state, prepared.plan,
            )
            observation = provider_preparation.review_final_candidate(
                self.workspace,
                prepared.run_dir,
                observation,
                load_project_config(prepared.repo),
                persistent_session=self.persistent_sessions,
                attempt_number=attempt_number,
                acceptance_supplement=(
                    prepared.acceptance_supplement if prepared.retry_reason == "acceptance_supplement" else None
                ),
                timeout_seconds=self.timeout_seconds,
                progress_reporter=self.progress_reporter,
                event_reporter=self._event,
                provider=self.provider,
                reviewer_runner=getattr(self.loop_runtime, "reviewer_runner", None),
            )
        self._event("Workspace 与 Core Artifact 已完成对账")
        routed = self.runtime.observe_machine(prepared.run_dir.name, observation)
        self._event(f"Supervisor 选择：{decision_label(routed, observation)}")
        routed = self._settle_candidate(prepared, routed, observation)
        if routed.state.phase == "finalizing":
            routed = self.runtime.finalize(routed.run_dir.name)
            self._event("Supervisor 已完成：ready_to_commit")
        return routed
    def _settle_candidate(
        self,
        prepared: PreparedVerificationRetry,
        routed: AgentRun,
        observation: AgentObservation,
    ) -> AgentRun:
        if prepared.candidate_ref is None:
            return routed
        outcome = None
        if observation.work_item_completed and routed.state.phase in {
            "ready",
            "finalizing",
        }:
            outcome = "accept"
        elif (
            routed.state.phase == "ready"
            and "repair" in routed.state.allowed_actions
        ):
            outcome = "repair"
        if outcome is None:
            return routed
        settled = self.runtime.settle_candidate(
            routed.run_dir.name,
            candidate_ref=prepared.candidate_ref,
            outcome=outcome,
        )
        self._event(
            "Candidate 已接受"
            if outcome == "accept"
            else "Candidate 已还原为待修复 WIP"
        )
        return settled
    def _observe_failure(
        self,
        prepared: PreparedVerificationRetry,
        operation_id: str,
        bound: AgentRun,
        *,
        reason: str,
        child_state: LoopAutomationState | None = None,
        finish_summary: dict[str, object] | None = None,
        post_core_scope: ScopeGateResult | None = None,
        plan_contradicted: bool = False,
    ) -> AgentRun:
        child_state = child_state or load_optional_child_state(
            prepared.child_dir,
            prepared.repo,
        )
        finish_summary = finish_summary or load_optional_finish(
            prepared.child_dir,
            prepared.child_dir.name,
        )
        current_iteration = (
            child_state.current_iteration
            if child_state is not None
            else prepared.child_state.current_iteration + 1
        )
        post_core_scope = post_core_scope or evaluate_plan_scope(
            prepared.repo,
            prepared.plan_scope_baseline,
            expected_head_sha=prepared.before.head_sha,
            iteration=current_iteration,
            comparison_base_sha=prepared.comparison_base_sha,
            comparison_paths=prepared.comparison_paths,
        )
        pre_scope_ref, post_scope_ref = write_plan_scope_pair(
            prepared.run_dir, operation_id, prepared.pre_core_scope, post_core_scope,
        )
        summary_ref = write_retry_child_summary(
            prepared,
            operation_id,
            child_state,
            finish_summary,
            failure_reason=reason,
        )
        evidence_refs = [
            operation_ref(operation_id),
            pre_scope_ref,
            post_scope_ref,
            summary_ref,
        ]
        snapshot = capture_bound_workspace(prepared.run_dir)
        tracked_unchanged = same_tracked_workspace(prepared.before, snapshot)
        if not tracked_unchanged:
            plan_contradicted = True
            reason = f"{reason}；tracked Workspace 已发生变化"
        observation = AgentObservation(
            observation_id=f"observation-{uuid4().hex[:12]}",
            work_item_id=bound.state.current_work_item,
            child_run=prepared.child_dir.name,
            operation_id=operation_id,
            worker_claim=prepared.source_claim.summary,
            machine_summary=reason,
            workspace_fingerprint=snapshot.fingerprint,
            changed_files=list(snapshot.changed_files),
            evidence_refs=evidence_refs,
            evidence_sha256=hash_evidence_refs(prepared.run_dir, evidence_refs),
            authority="machine_reconcile",
            operation_started=True,
            workspace_explained=(
                not snapshot.unsafe_index_paths and snapshot.git_control_complete
            ),
            external_side_effects="none",
            plan_contradicted=plan_contradicted,
            verification="blocked",
            core_evidence="stale" if prepared.retry_reason == "core_evidence_recheck" else "not_run",
            risk="not_run",
            review="not_run",
        )
        routed = self.runtime.observe_machine(prepared.run_dir.name, observation)
        self._event(f"Core 处理已停止：{reason}")
        return routed
    def _event(self, message: str) -> None:
        if self.event_reporter is not None:
            self.event_reporter(message)
