"""受控 Core 投影：展示内容不能决定已批准范围内的风险返修。"""

from copy import deepcopy

import pytest

from vega.agent_change_contract import (
    ChangeAuthorityEnvelope, ChangeContract, approve_change_contract,
)
from vega.agent_core_observation import pending_risk_repair_is_authorized
from vega.models import GateResult, LoopIterationState
from vega.review_contract import ReviewVerdict


def _facts():
    contract = approve_change_contract(ChangeContract(
        task_id="risk-repair", goal="修复范围内问题", acceptance=["保持拒绝边界"],
        required_verification=["python -m pytest"], allow_pending_risk_repair=True,
        authorized_risk_reviews=["access-control"],
        authority_envelope=ChangeAuthorityEnvelope(allowed_paths=["policy.py"]),
    ), actor="user")
    latest = LoopIterationState(
        iteration=1, verification_status="passed", reviewer_status="success",
        verdict="request_changes", risk_gate_status="success",
        risk_gate_recommendation="human-review", scope_gate_status="success",
        scope_gate_post_verification_status="success", scope_gate_pre_review_status="success",
    )
    gate = GateResult.model_validate({
        "risk": "high", "recommendation": "human-review", "changed_files": ["policy.py"],
        "reasons": [{"code": "required_risk_review", "severity": "high", "message": "必审"}],
        "required_reviews": [{"id": "access-control", "label": "权限",
                              "matched_files": ["policy.py"]}],
    })
    review = ReviewVerdict.model_validate({
        "verdict": "request_changes", "summary": "修复范围内拒绝分支",
        "findings": [{"severity": "major", "file": "policy.py", "line": 1,
                      "title": "拒绝分支错误", "evidence": "当前Diff", "recommendation": "修复拒绝"}],
        "risk_disclosures": [{"risk_id": "access-control", "assessment": "issue_found",
            "locations": [{"file": "policy.py", "line": 1}], "change_summary": "权限分支",
            "evidence": "当前Diff", "residual_risk": "仍需人工检查"}],
    })
    finish = {"finish_status": "needs_fix", "verification_passed": True, "latest_verification_failed": False,
              "verification_results": [{"iteration": 1, "command_count": 1, "selected_command_count": 1,
                                        "failed_count": 0, "skipped_commands": [],
                                        "results": [{"status": "passed", "returncode": 0}]}],
              "artifact_integrity": {"valid": True}, "evidence_freshness": {"fresh": True},
              "risk_gate_results": [gate.model_dump()], "latest_verdict": review.model_dump()}
    return contract, latest, finish


@pytest.mark.parametrize("screen", [None, {}, {"actual_changes": {"budget_findings": ["展示文字"]}}])
def test_risk_repair_uses_core_projection_not_first_screen(screen):
    contract, latest, finish = _facts()
    if screen is not None:
        finish["first_screen"] = screen
    assert pending_risk_repair_is_authorized(contract, latest, finish)


@pytest.mark.parametrize("damage", [
    "approval", "authorization", "missing_gate", "bad_gate", "integrity", "stale",
    "verification", "scope", "budget", "other_high_risk", "missing_review", "disclosure",
    "suggestion", "external_write", "missing_pass", "not_passed", "missing_failure_flag",
    "needs_human", "not_run", "failed_count",
])
def test_risk_repair_rejects_missing_or_blocking_facts(damage):
    contract, latest, finish = _facts()
    # 展示仍声称可返修，不能代替缺失或失败的权威事实。
    gate = finish["risk_gate_results"][0]
    finish["first_screen"] = {"actual_changes": {
        "required_reviews": deepcopy(gate["required_reviews"]),
        "high_risk_findings": deepcopy(gate["reasons"]), "budget_findings": [],
        "changed_files": ["policy.py"],
    }}
    if damage == "approval":
        contract = contract.model_copy(update={"approved_digest": "0" * 64})
    elif damage in {"authorization", "external_write"}:
        draft = contract.model_copy(deep=True)
        if damage == "authorization":
            draft.authorized_risk_reviews = []
        else:
            draft.side_effect_policy.external_write_during_validation = True
        contract = approve_change_contract(draft, actor="user")
    elif damage == "missing_gate":
        finish.pop("risk_gate_results")
    elif damage == "bad_gate":
        finish["risk_gate_results"] = [{}]
    elif damage == "integrity":
        finish["artifact_integrity"]["valid"] = False
    elif damage == "stale":
        finish["evidence_freshness"]["fresh"] = False
    elif damage == "verification":
        latest.verification_status = "failed"
    elif damage == "missing_pass":
        finish.pop("verification_passed")
    elif damage == "not_passed":
        finish["verification_passed"] = False
    elif damage == "missing_failure_flag":
        finish.pop("latest_verification_failed")
    elif damage == "needs_human":
        finish["finish_status"] = "needs_human"
    elif damage == "not_run":
        latest.verification_status = "skipped"
    elif damage == "failed_count":
        latest.verification_failed_count = 1
    elif damage == "scope":
        latest.scope_gate_pre_review_status = "failed"
    elif damage in {"budget", "other_high_risk"}:
        gate["reasons"].append({"code": "budget_diff_lines" if damage == "budget" else "unknown",
                                "severity": "high", "message": "阻断"})
    elif damage == "missing_review":
        finish.pop("latest_verdict")
    elif damage == "disclosure":
        finish["latest_verdict"]["risk_disclosures"] = []
    elif damage == "suggestion":
        finish["latest_verdict"]["findings"][0]["severity"] = "suggestion"
    assert not pending_risk_repair_is_authorized(contract, latest, finish)


@pytest.mark.parametrize("damage", ["empty", "wrong_round", "incomplete", "failed", "unfinished"])
def test_pending_repair_requires_completed_current_verification(damage):
    contract, latest, finish = _facts()
    record = finish["verification_results"][0]
    if damage == "empty":
        finish["verification_results"] = []
    elif damage == "wrong_round":
        record["iteration"] = 2
    elif damage == "incomplete":
        record["results"] = []
    elif damage == "failed":
        record["results"][0]["status"] = "failed"
    else:
        latest.lifecycle = "interrupted"
    assert not pending_risk_repair_is_authorized(contract, latest, finish)


@pytest.mark.parametrize("returncode", [1, False, None])
def test_pending_repair_rejects_invalid_returncode(returncode):
    contract, latest, finish = _facts()
    finish["verification_results"][0]["results"][0]["returncode"] = returncode
    assert not pending_risk_repair_is_authorized(contract, latest, finish)
