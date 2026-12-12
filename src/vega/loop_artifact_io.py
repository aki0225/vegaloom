"""Loop 文本产物的读写、摘要与门禁报告解析。"""

import hashlib
import json
import os
import time
from contextlib import suppress
from pathlib import Path

from .redaction import redact_text


def write_model_json(path: Path, payload: object, temp_path: Path) -> None:
    """同目录独占创建临时文件，写完后原子替换已脱敏的模型。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    created = None
    try:
        with temp_path.open("x", encoding="utf-8", newline="\n") as stream:
            created = os.fstat(stream.fileno())
            stream.write(text)
        for attempt in range(10):
            if not os.path.samestat(created, temp_path.lstat()):
                raise OSError("模型临时文件已被替换")
            try:
                os.replace(temp_path, path)
                return
            except PermissionError:
                time.sleep(0.02)
                if attempt == 9:
                    raise
    except BaseException:
        # 同名冲突或路径已被替换时，不能删除其他写入者的文件。
        with suppress(OSError):
            if created is not None and os.path.samestat(created, temp_path.lstat()):
                temp_path.unlink()
        raise


def write_text_artifact(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(redact_text(text), encoding="utf-8")


def copy_if_exists(source: Path, target: Path, *, preserve_bytes: bool = False) -> None:
    if source.exists():
        if preserve_bytes:
            content = source.read_bytes()
            text = content.decode("utf-8")
            # 已脱敏 Brief 按原始字节绑定；仍需脱敏时沿原路径写入并由完整性门禁拒绝。
            if redact_text(text) == text:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                return
        write_text_artifact(
            target,
            source.read_text(encoding="utf-8", errors="replace"),
        )


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_native_text_artifact(path: Path) -> str:
    """精确逆转 write_redacted_text 的本机换行转换，保留内容自带的 CR。"""
    raw = path.read_bytes().decode("utf-8")
    if os.linesep == "\n":
        return raw
    text = raw.replace(os.linesep, "\n")
    if text.replace("\n", os.linesep) != raw:
        raise ValueError("文本 Artifact 与本机写入格式不一致")
    return text


def read_artifact_text(path: Path, prefix: str, issues: list[str]) -> str | None:
    if not path.is_file():
        issues.append(f"{prefix}_missing")
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        issues.append(f"{prefix}_unreadable")
        return ""


def read_gate_texts(
    result_path: Path,
    report_path: Path,
    result_hash: object,
    report_hash: object,
    gate: str,
    issues: list[str],
) -> tuple[str | None, str | None]:
    result = read_artifact_text(result_path, f"{gate}_result", issues)
    report = read_artifact_text(report_path, f"{gate}_report", issues)
    for kind, text, expected in (("result", result, result_hash), ("report", report, report_hash)):
        if not expected:
            issues.append(f"{gate}_{kind}_hash_missing")
        elif expected != sha256_text(text or ""):
            issues.append(f"{gate}_{kind}_hash_mismatch")
    return result, report


def parse_gate_json(text: str | None, prefix: str, issues: list[str]) -> dict[str, object] | None:
    if text is None:
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        issues.append(f"{prefix}_invalid_json")
        return None
    if not isinstance(payload, dict):
        issues.append(f"{prefix}_schema_invalid")
        return None
    return payload


def parse_gate_report(
    text: str | None, start: str, end: str, prefix: str, issues: list[str],
) -> dict[str, object] | None:
    if text is None:
        return None
    if text.count(start) != 1:
        issues.append(f"{prefix}_missing")
        return None
    binding, marker, _ = text.partition(start)[2].partition(end)
    if not marker:
        issues.append(f"{prefix}_invalid")
        return None
    return parse_gate_json(binding, prefix, issues)


def matches_gate_integer(value: object, expected: int) -> bool:
    return type(value) is int and value == expected
