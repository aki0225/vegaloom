from __future__ import annotations

import json
import re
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


def independent_records(records: object, *, allow_worker: bool = False) -> list[dict]:
    # 脱敏占位符可能扩长，原始输入长度只由提交入口检查。
    allowed = {"host_observation", "tool_transcript"}
    if not isinstance(records, list) or not 1 <= len(records) <= 4 or not all(
        isinstance(record, dict) and record.keys() == {"check", "action", "result", "uncovered", "source"}
        and all(isinstance(value, str) and value.strip() for value in record.values())
        and record["source"] in (allowed | {"worker_report"} if allow_worker else allowed)
        for record in records
    ):
        raise ValueError("验收补充记录或独立来源无效")
    return [record for record in records if record["source"] in allowed]


def require_rechecks(host: dict, required: Iterable[str]) -> None:
    refs = host.get("rechecks", [])
    if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs) or sorted(refs) != sorted(required):
        raise ValueError("rechecks 必须逐一列出本项全部反例候选 SHA，不可重复")
    if refs or host.get("counterexample"):
        independent_records(host.get("records"))


def _host_block(host: dict) -> str | None:
    groups = host.get("prior_counterexamples", {})
    if not isinstance(groups, dict) or len(groups) > 10 or host["candidate_sha"] in groups:
        raise ValueError("历史反例分组无效")
    for sha, records in groups.items():
        if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
            raise ValueError("历史反例候选 SHA 无效")
        independent_records(records)
    if groups and "rechecks" not in host and not host.get("counterexample"):
        return "acceptance_missing"
    require_rechecks(host, groups)
    return "human_decision" if host.get("counterexample") else None


def host_acceptance_block(supplement: str) -> str | None:
    """仅识别 Reflect 封装的宿主字段，不解析项目材料或记录正文。"""
    if not supplement:
        return None
    envelope = json.loads(supplement)
    if envelope.get("authority") != "untrusted_acceptance_statements":
        return None
    raw = envelope.get("host")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("宿主补验材料缺失或格式错误")
    if not raw.lstrip().startswith("{"):
        return None  # 旧 Reflect 可携带纯文本宿主说明。
    host = json.loads(raw)
    if (
        not isinstance(host, dict) or host.get("authority") != "untrusted_host_acceptance_statement"
        or host.get("candidate_sha") != envelope["candidate_sha"]
        or not isinstance(host.get("counterexample", False), bool)
    ):
        raise ValueError("宿主补验来源、候选或反例标记无效")
    return _host_block(host)


def enforce_host_acceptance(verdict: ReviewVerdict, block: str | None) -> ReviewVerdict:
    if not block or verdict.verdict != "approve":
        return verdict
    return verdict.model_copy(update={
        "verdict": "needs_human", "needs_human_reason": block,
        "summary": ("新候选缺少历史反例的独立复测记录。" if block == "acceptance_missing"
                    else "Reviewer 的 approve 与宿主报告的验收反例冲突，须人工核实。"),
    })
