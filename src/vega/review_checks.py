from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from .review_contract import ReviewVerdict


@dataclass(frozen=True)
class ReviewCheck:
    """本次检查的事实与报告文字分离，不引入新的持久化格式。"""

    status: Literal["pass", "fail", "warn"]
    message: str

    def __str__(self) -> str:
        return self.message


def review_checks_failed(checks: Iterable[ReviewCheck]) -> bool:
    return any(check.status == "fail" for check in checks)


def has_host_counterexample(supplement: str) -> bool:
    """仅识别 Reflect 封装的宿主字段，不解析项目材料或记录正文。"""
    if not supplement:
        return False
    envelope = json.loads(supplement)
    if envelope.get("authority") != "untrusted_acceptance_statements":
        return False
    raw = envelope.get("host")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("宿主补验材料缺失或格式错误")
    if not raw.lstrip().startswith("{"):
        return False  # 旧 Reflect 可携带纯文本宿主说明。
    host = json.loads(raw)
    if (
        not isinstance(host, dict) or host.get("authority") != "untrusted_host_acceptance_statement"
        or host.get("candidate_sha") != envelope["candidate_sha"]
        or not isinstance(host.get("counterexample", False), bool)
    ):
        raise ValueError("宿主补验来源、候选或反例标记无效")
    return host.get("counterexample", False)


def enforce_host_counterexample(verdict: ReviewVerdict, marked: bool) -> ReviewVerdict:
    if not marked or verdict.verdict != "approve":
        return verdict
    return verdict.model_copy(update={
        "verdict": "needs_human", "needs_human_reason": "human_decision",
        "summary": "Reviewer 的 approve 与宿主报告的验收反例冲突，须人工核实。",
    })
