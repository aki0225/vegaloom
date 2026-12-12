"""持久 Codex Worker 最后一次专项检查的窄投影。绝不执行或转发命令。"""

from __future__ import annotations

import ast
import re
import shlex
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .agent_change_contract import ChangeContract
from .agent_contract_support import canonical_digest
from .redaction import is_sensitive_key, redact_text
from .workspace_check import capture_review_workspace


_CASE = r"^[1-9][0-9]?:(normal|boundary|invalid|regression|compatibility|invariant)$"
_OBSERVATION = (
    _CASE[:-1] + r":(Eq|NotEq|Is|IsNot|In|NotIn|Lt|LtE|Gt|GtE):"
    r"(project_result|None|True|False|int|float|(?:str|bytes|dict|list|tuple|set)\[[0-9]{1,4}\])$"
)
Case = Annotated[str, StringConstraints(pattern=_OBSERVATION)]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]

CHECK_PROMPT = """
若固定测试未覆盖本轮行为且已获准在现有沙箱运行 Python，在最后编辑后主动补验。
在仓库根目录用最后一次工具调用单独执行以下格式，不落盘、不联网、不申请扩权；
替换示例导入和断言，按“最终合同条件”原顺序编号 1..{count}，冒号后选
normal/boundary/invalid/regression/compatibility/invariant。可用已配置 Python 绝对路径和 -I -B；
src 布局可先 import sys 并 sys.path.insert(0, "src")。可在内存定义示例类、函数和简单变量。
直接导入本次修改的项目包，可定义派生类。用 1..4 条顶层 assert 比较项目调用结果与预期字面量，
每条都带标签。仅按任务需要区分条件，显式检查实例化、正常往返、配置优先级或异常行为；无法验证的如实说明。
仅用声明和项目调用，不重定义 print 或提前输出，只在最后打印一次标记。
首选单引号 -c，脚本内只用双引号，不拼接命令、不做 shell 插值。
python3 -B -c '
from package import function
assert function(0) == 0, "1:boundary"
print("VEGA_CHECK_V1", __debug__)
'
无法合法执行或失败时如实报告缺口；该辅助材料不替代控制器验证。
"""


class WorkerChecks(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    operation_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    session: Digest
    fingerprint: Digest
    mentions: tuple[Digest, ...] = Field(max_length=8)
    partial: bool
    cases: tuple[Case, ...] = Field(min_length=1, max_length=4)


def contract_symbols(contract: ChangeContract) -> dict[str, str]:
    if not contract.approval_is_current():
        return {}
    text = redact_text("\n".join([contract.goal, *contract.acceptance]))
    # 只从合同取回原名。辅助进程只接收和返回摘要值，不透传脚本中的新名称。
    words = re.findall(r"""[A-Za-z0-9_./\\@'":=-]+""", text)
    names = (name for word in words if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*\.?", word)
             and not word.endswith(".py") for name in word.split(".") if 2 <= len(name) <= 32)
    return {canonical_digest({"symbol": name}): name for name in list(dict.fromkeys(names))[:128]
            if not is_sensitive_key(name) and not re.search(r"token|secret|passw|credential|private|auth|api_?key|redacted", name, re.I)}


def session_digest(thread: str, turn: str) -> str:
    return canonical_digest({"thread": thread, "turn": turn})


def _script(command: str) -> str:
    # App Server 可能把 shell 包装一起展示。只解开一层，拒绝附加命令及提前结束的 heredoc。
    if any(char in command for char in ("$", "`", "\r", "\x00")):
        return ""
    if re.match(r"(?:/bin/)?(?:ba|z)?sh ", command):
        _, flag, command = shlex.split(command)
        if flag not in {"-c", "-lc"}:
            return ""
    match = re.fullmatch(r"([^\n]+?) (?:-c '([^']+)'|- <<'PY'\n(.+)\nPY)\n?", command, re.S)
    if not match:
        return ""
    python, *args = shlex.split(match[1])
    if not re.fullmatch(r"(?:[\w./ -]+/)?python(?:3(?:\.\d+)?)?", python):
        return ""
    if args not in (["-B"], ["-I", "-B"], ["-B", "-I"]):
        return ""
    return match[2] or ("" if "PY" in match[3].splitlines() else match[3])


def _imports(node: ast.Import | ast.ImportFrom, roots: set[str], names: dict[str, bool], symbols: set[str]) -> None:
    module = node.module if isinstance(node, ast.ImportFrom) else None
    for alias in node.names:
        name = alias.asname or alias.name.split(".")[0]
        if name == "*":
            raise ValueError
        names.pop(name, None)
        if (module or alias.name).split(".")[0] in roots:
            names[name] = False
            if module:
                symbols.add(alias.name)


def _origin(expr: ast.expr, names: dict[str, bool]) -> bool | None:
    """None 为无关值，False 为项目符号，True 为沿项目符号调用的结果。"""
    called = False
    while isinstance(expr, (ast.Attribute, ast.Subscript, ast.Call)):
        if isinstance(expr, ast.Call):
            called = True
            expr = expr.func
        else:
            expr = expr.value
    if isinstance(expr, ast.Name) and expr.id in names:
        return called or names[expr.id]
    return None


def _expected(expr: ast.expr) -> str:
    value = ast.literal_eval(expr)
    if value is None or isinstance(value, bool):
        return str(value)
    kind = type(value).__name__
    return kind if isinstance(value, (int, float)) else f"{kind}[{len(value)}]"


def _actual(expr: ast.expr, names: dict[str, bool]) -> bool:
    if isinstance(expr, ast.Compare):
        return (
            len(expr.ops) == 1 and all(_origin(side, names) for side in (expr.left, *expr.comparators))
            and ast.dump(expr.left) != ast.dump(expr.comparators[0])
        )
    return bool(_origin(expr, names))


def _case(node: ast.Assert, names: dict[str, bool]) -> str | None:
    test = node.test
    if not isinstance(test, ast.Compare) or not isinstance(node.msg, ast.Constant):
        raise ValueError
    if not isinstance(node.msg.value, str) or not re.fullmatch(_CASE, node.msg.value):
        raise ValueError
    if len(test.ops) != 1:
        return None
    left, right = test.left, test.comparators[0]
    if isinstance(left, (ast.Tuple, ast.List)):
        if type(right) is not type(left) or len(right.elts) != len(left.elts):
            return None
        if not left.elts or not all(_actual(item, names) for item in left.elts):
            return None
    elif not _actual(left, names):
        return None
    try:
        expected = "project_result" if _actual(test, names) else _expected(right)
        return f"{node.msg.value}:{type(test.ops[0]).__name__}:{expected}"
    except (ValueError, TypeError):
        return None


def _record_symbols(node: ast.AST, names: dict[str, bool], symbols: set[str]) -> None:
    if isinstance(node, ast.Attribute) and _origin(node, names) is not None:
        symbols.add(node.attr)
    if isinstance(node, ast.Call) and _origin(node, names) is not None:
        symbols.update(key.arg for key in node.keywords if key.arg)


def _validate_statement(statement: ast.stmt, names: dict[str, bool], symbols: set[str]) -> None:
    # 检查整个子树，类体、默认参数和赋值右侧也可能在首个断言之前运行。
    for node in ast.walk(statement):
        _record_symbols(node, names, symbols)
        match node:
            case ast.Name(id="print") | ast.Name(id="len", ctx=ast.Store()) | ast.arg(arg="len"):
                raise ValueError
            case ast.alias(name=name, asname=alias) if (alias or name.split(".")[0]) in {"print", "len", "*"}:
                raise ValueError
            case ast.ClassDef() | ast.FunctionDef():
                if node.name in {"print", "len"} or node.decorator_list:
                    raise ValueError
            case ast.Constant(value=str(text)) if "VEGA_CHECK_V1" in text:
                raise ValueError
            case ast.Call() if _origin(node, names) is None and ast.unparse(node.func) != "len":
                raise ValueError
            case ast.Assign(targets=[ast.Name()]) | ast.Pass() | ast.Return() | ast.Assert():
                continue
            case ast.stmt() if node is not statement or not isinstance(node, (ast.Import, ast.ImportFrom)):
                raise ValueError


def _cases(source: str, paths: tuple[str, ...], symbols: set[str]) -> tuple[str | None, ...]:
    roots = {path.removeprefix("src/").split("/")[0].removesuffix(".py")
             for path in paths if path.endswith(".py")}
    body = ast.parse(source).body
    if (source.count("VEGA_CHECK_V1") != 1 or not body
            or ast.unparse(body.pop()) != "print('VEGA_CHECK_V1', __debug__)"):
        return ()
    cases = []
    names: dict[str, bool] = {}
    for node in body:
        if isinstance(node, ast.Expr) and ast.unparse(node) == "sys.path.insert(0, 'src')":
            continue
        _validate_statement(node, names, symbols)
        match node:
            case ast.Import() | ast.ImportFrom():
                _imports(node, roots, names, symbols)
            case ast.Assign(targets=[ast.Name(id=name)], value=value):
                origin = _origin(value, names)
                names.pop(name, None)
                if origin is not None:
                    names[name] = origin
            case ast.ClassDef() | ast.FunctionDef():
                names.pop(node.name, None)
                if isinstance(node, ast.ClassDef) and any(_origin(base, names) is not None for base in node.bases):
                    names[node.name] = False
            case ast.Assert():
                cases.append(_case(node, names))
            case _:
                return ()
    return tuple(cases)


def _successful(item: dict) -> bool:
    return (
        item.get("status") == "completed" and type(item.get("exitCode")) is int and item["exitCode"] == 0
        and item.get("aggregatedOutput") in ("VEGA_CHECK_V1 True", "VEGA_CHECK_V1 True\n", "VEGA_CHECK_V1 True\r\n")
    )


class CheckCollector:
    """每个 Turn 独占；任何后续工具、并行或不匹配事件均不能沿用旧结果。"""

    def __init__(self, repo: Path, thread: str, turn: str, operation: str, symbol_digests: tuple[str, ...] = ()):
        self.symbol_digests = symbol_digests
        self.repo = repo
        self.thread = thread
        self.turn = turn
        self.operation = operation
        self.pending: tuple[str, str, WorkerChecks] | None = None
        self.result: WorkerChecks | None = None
        self.active: set[str] = set()
        self.seen: set[str] = set()

    def invalidate(self) -> None:
        self.pending = self.result = None

    def observe(self, method: str, params: dict[str, object]) -> None:
        item = params.get("item")
        if not isinstance(item, dict) or params.get("threadId") != self.thread or params.get("turnId") != self.turn:
            self.invalidate()
            return
        if item.get("type") in ("reasoning", "agentMessage", "plan"):
            return
        pending = self.pending
        self.invalidate()
        key = item.get("id")
        if not isinstance(key, str) or not 0 < len(key) <= 256:
            return
        if method == "item/started":
            if not self.active and key not in self.seen and len(self.seen) < 4:
                self._start(key, item)
            self.active.add(key)
        elif method == "item/completed":
            self.active.discard(key)
            if pending and pending[:2] == (key, self._command(item)) and _successful(item):
                self.result = pending[2]

    def _command(self, item: dict) -> str | None:
        command = item.get("command")
        if (
            item.get("type") == "commandExecution" and item.get("cwd") in (str(self.repo), self.repo.as_uri())
            and item.get("source") in ("agent", "unifiedExecStartup", "unified_exec_startup")
            and isinstance(command, str) and len(command) <= 8192 and "VEGA_CHECK_V1" in command
        ):
            return command
        return None

    def _start(self, key: str, item: dict) -> None:
        command = self._command(item)
        if not command or item.get("status") != "inProgress":
            return
        self.seen.add(key)
        try:
            source = _script(command)
            if not source:
                return
            snapshot = capture_review_workspace(self.repo)
            if (not snapshot.unstaged_diff or snapshot.staged_diff or snapshot.untracked_files
                    or snapshot.unsafe_index_paths or not snapshot.git_control_complete
                    or not snapshot.ignored_manifest_complete):
                return
            symbols: set[str] = set()
            cases = _cases(source, snapshot.changed_files, symbols)
            matched = {canonical_digest({"symbol": name}) for name in symbols}
            if len(cases) > 4:
                return
            self.pending = key, command, WorkerChecks(
                operation_id=self.operation, session=session_digest(self.thread, self.turn),
                mentions=tuple(key for key in self.symbol_digests if key in matched)[:8],
                fingerprint=snapshot.fingerprint, partial=None in cases, cases=tuple(c for c in cases if c),
            )
        except (OSError, ValueError, RuntimeError, SyntaxError, TypeError, OverflowError):
            return
