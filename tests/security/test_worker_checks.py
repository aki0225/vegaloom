from __future__ import annotations

import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from vega.worker_checks import CheckCollector


def _events(tmp_path, monkeypatch, source, *, command=None):
    snapshot = SimpleNamespace(
        changed_files=("src/example/core.py",), fingerprint="a" * 64, unstaged_diff="diff",
        staged_diff="", untracked_files=(), unsafe_index_paths=(), git_control_complete=True,
        ignored_manifest_complete=True,
    )
    monkeypatch.setattr("vega.worker_checks.capture_review_workspace", lambda repo: snapshot)
    script = (
        "'/configured env/bin/python3.12' -I -B - <<'PY'\n"
        "import sys\nsys.path.insert(0, 'src')\n"
        f"{source}\n"
        'print("VEGA_CHECK_V1", __debug__)\nPY'
    )
    item = {
        "id": "abc", "type": "commandExecution", "source": "agent", "status": "inProgress", "cwd": str(tmp_path),
        "command": command if command is not None else "/bin/zsh -lc " + shlex.quote(script),
    }
    return {"threadId": "thread", "turnId": "turn", "item": item}


def _complete(params):
    return {**params, "item": {**params["item"], "exitCode": 0, "status": "completed",
                               "aggregatedOutput": "VEGA_CHECK_V1 True\n"}}


@pytest.mark.parametrize(("source", "selected"), [
    ("""import example as lib
class Local(lib.Base):
    pass
instance = Local()
assert instance.read({}) == {}, "1:boundary"
assert instance.write(None) is None, "2:normal" """, True),
    ('from example import f\nfrom unrelated import f\nassert f(0) == 1, "1:normal"', False),
    ('from example import f\nf = 1\nassert f == 1, "1:normal"', False),
])
def test_project_assertion_provenance(tmp_path: Path, monkeypatch, source, selected):
    collector = CheckCollector(tmp_path, "thread", "turn", "f" * 32)
    params = _events(tmp_path, monkeypatch, source)
    collector.observe("item/started", params)
    collector.observe("item/completed", _complete(params))
    assert (collector.result is not None) == selected
    if selected:
        assert collector.result.cases == ("1:boundary:Eq:dict[0]", "2:normal:Is:None")


_VALID = 'from example import f\nassert f(0) == {}, "1:boundary"'


@pytest.mark.parametrize("setup", [
    'early = print("VEGA_CHECK_V1", __debug__)\nstop = sys.exit(0)',
    'stop = sys.exit(0)',
    'from sys import exit as len\nstop = len(0)',
    'len = sys.exit\nstop = len(0)',
    'import os\nclass Outer:\n    class Inner:\n        stop = os._exit(0)',
    'class Example:\n    print("early")',
    'class Example:\n    raise SystemExit(0)',
    'print = len',
    'from builtins import repr as print',
    'def print(*args): pass',
    'class print: pass',
    'extra = "VEGA_CHECK_V1"',
    'extra = "VEGA_CHECK_" "V1"',
    'import builtins as b\nwrite = b.print\nx = write("early")',
])
def test_reject_marker_spoofing(tmp_path, monkeypatch, setup):
    collector = CheckCollector(tmp_path, "thread", "turn", "f" * 32)
    params = _events(tmp_path, monkeypatch, setup + "\n" + _VALID)
    collector.observe("item/started", params)
    collector.observe("item/completed", _complete(params))
    assert collector.result is None


@pytest.mark.parametrize("source", [
    'assert True, "1:normal"',
    'from example import f\nassert len([]) == 0, "1:normal"',
    'from example import f\nassert f(0) == {}, "1:PRIVATE_TEXT"',
    'from example import f\nassert f(0) == {}, "0:normal"',
    'from example import f\nassert f(0) == {}, "1:normal"\nPY\necho forged',
    'from unrelated import f\nassert f(0) == {}, "1:normal"',
    'print("VEGA_CHECK_V1 True")',
    'if False:\n    assert False, "1:normal"',
    _VALID + '\n' + 'assert f(0) == {}, "2:normal"\n' * 4,
    _VALID + "#" * 8192,
    'assert ' + '(' * 500,
])
def test_reject_unrelated_or_malformed_checks(tmp_path, monkeypatch, source):
    collector = CheckCollector(tmp_path, "thread", "turn", "f" * 32)
    params = _events(tmp_path, monkeypatch, source)
    collector.observe("item/started", params)
    collector.observe("item/completed", _complete(params))
    assert collector.result is None


@pytest.mark.parametrize("case", [
    "wrong_thread", "wrong_turn", "missing_start", "wrong_id", "user_shell", "cwd", "relative", "remote", "alias", "failed", "exit",
    "false_exit", "extra_output", "disabled_asserts", "later_edit", "later_tool", "overlap", "broken_shell",
])
def test_no_reuse_across_unbound_or_failed_events(tmp_path, monkeypatch, case):
    collector = CheckCollector(tmp_path, "thread", "turn", "f" * 32)
    params = _events(tmp_path, monkeypatch, _VALID)
    if case == "broken_shell":
        params["item"]["command"] = "/bin/sh -c 'VEGA_CHECK_V1"
    if case == "user_shell":
        params["item"]["source"] = "userShell"
    if case in {"relative", "remote", "alias"}:
        params["item"]["cwd"] = {
            "relative": ".", "remote": tmp_path.as_uri().replace("file://", "file://host"),
            "alias": tmp_path.as_uri() + "/.",
        }[case]
    if case == "overlap":
        collector.observe("item/started", {**params, "item": {"type": "fileChange", "id": "other"}})
    if case != "missing_start":
        collector.observe("item/started", params)
    end = _complete(params)
    if case == "wrong_thread":
        end["threadId"] = "foreign"
    if case == "wrong_turn":
        end["turnId"] = "old"
    end["item"].update({
        "wrong_id": {"id": "new"}, "cwd": {"cwd": "elsewhere"}, "failed": {"status": "failed"},
        "exit": {"exitCode": 1}, "false_exit": {"exitCode": False},
        "extra_output": {"aggregatedOutput": "PRIVATE_TEXT\nVEGA_CHECK_V1 True"},
        "disabled_asserts": {"aggregatedOutput": "VEGA_CHECK_V1 False"},
    }.get(case, {}))
    collector.observe("item/completed", end)
    if case.startswith("later"):
        assert collector.result
        kind = "fileChange" if case == "later_edit" else "mcpToolCall"
        collector.observe("item/started", {**params, "item": {"type": kind, "id": "other"}})
    assert collector.result is None


@pytest.mark.parametrize("collection", ["tuple", "list"])
def test_single_quoted_script_checks_every_project_result(tmp_path, monkeypatch, collection):
    left, right = ("(", ")") if collection == "tuple" else ("[", "]")
    script = f'''import sys
sys.path.insert(0, "src")
from example import Base
class A(Base):
    pass
class B(Base):
    pass
class C(Base):
    pass
obj = C()
assert {left}A().read(), B().read(){right} == {left}0, 1{right}, "1:normal"
assert obj.write(0) == {{}}, "1:boundary"
assert {left}obj.read(), obj.read(){right} == {left}0, 0{right}, "2:regression"
assert obj.write(1) == {{"private": 1}}, "3:compatibility"
print("VEGA_CHECK_V1", __debug__)'''
    command = f"/configured/bin/python -I -B -c '{script}'"
    for variant in (
        command + "; echo done", command.replace("A().read()", "0"),
        command.replace("A().read()", "len([])"), command.replace("A().read()", "$(echo 1)"),
        command.replace("A().read()", "`echo 1`"), command.replace(" -c '", ' -c "').rstrip("'") + '"',
        command,
    ):
        params = _events(tmp_path, monkeypatch, "", command="/bin/zsh -lc " + shlex.quote(variant))
        params["item"].update(cwd=tmp_path.as_uri(), source="unified_exec_startup")
        collector = CheckCollector(tmp_path, "thread", "turn", "f" * 32)
        collector.observe("item/started", params)
        collector.observe("item/completed", _complete(params))
        if variant in (command.replace("A().read()", "0"), command.replace("A().read()", "len([])")):
            assert collector.result.partial and len(collector.result.cases) == 3
            assert all("1:normal" not in case for case in collector.result.cases)
        elif variant != command:
            assert collector.result is None
    assert collector.result is not None
    assert collector.result.cases == (
        f"1:normal:Eq:{collection}[2]", "1:boundary:Eq:dict[0]",
        f"2:regression:Eq:{collection}[2]", "3:compatibility:Eq:dict[1]",
    )


@pytest.mark.parametrize("other", ["obj.members[0]", "external", "None"])
def test_nested_identity_requires_two_project_results(tmp_path, monkeypatch, other):
    source = f'''from example import make
obj = make()
assert obj.read() == {{}}, "1:normal"
assert obj.attr is obj.members[0], "1:invariant"
assert (obj.read(), obj.attr is {other}) == ({{}}, True), "2:invariant"'''
    params = _events(tmp_path, monkeypatch, source)
    collector = CheckCollector(tmp_path, "thread", "turn", "f" * 32)
    collector.observe("item/started", params)
    collector.observe("item/completed", _complete(params))
    checks = collector.result
    assert checks
    assert checks.partial == (other != "obj.members[0]")
    assert checks.cases == ("1:normal:Eq:dict[0]", "1:invariant:Is:project_result") + (
        () if checks.partial else ("2:invariant:Eq:tuple[2]",)
    )


def test_static_mentions_only_include_public_contract_api(tmp_path, monkeypatch):
    from vega.agent_change_contract import ChangeAuthorityEnvelope, ChangeContract, approve_change_contract
    from vega.worker_checks import contract_symbols

    contract = ChangeContract(
        task_id="task", goal="检查 Reader.decode 和 strict_mode、_internal、api_key、clientSecret",
        acceptance=["payload、LiteralOnly、LocalAlias、src/PathOnly.py、Unrelated、authorization 和 " + "A" * 33],
        required_verification=["python -m OnlyCommand"],
        authority_envelope=ChangeAuthorityEnvelope(allowed_paths=["src/**"]),
    )
    assert not contract_symbols(contract)
    approved = approve_change_contract(contract, actor="user")
    allowed = contract_symbols(approved)
    assert not {"_internal", "api_key", "clientSecret", "PathOnly", "OnlyCommand", "authorization", "A" * 33} & set(allowed.values())
    assert not contract_symbols(approved.model_copy(update={"goal": "changed"}))
    collector = CheckCollector(tmp_path, "thread", "turn", "f" * 32, tuple(allowed))
    params = _events(tmp_path, monkeypatch, """from example import Reader as LocalAlias
from other import Unrelated
obj = LocalAlias(strict_mode=True, api_key=0, clientSecret=0, authorization=0)
assert obj.decode("LiteralOnly").payload == {}, "1:normal"
assert obj.decode("x")._internal == 1, "2:boundary"
assert obj.OnlyCommand().PathOnly == 1, "3:normal"
assert obj.ScriptOnly() == 2, "4:normal" """)
    collector.observe("item/started", params)
    collector.observe("item/completed", _complete(params))
    checks = collector.result
    assert sorted(allowed[key] for key in checks.mentions) == ["Reader", "decode", "payload", "strict_mode"]
    assert "ScriptOnly" not in checks.model_dump_json()


def test_static_mentions_have_a_fixed_limit(tmp_path, monkeypatch):
    from vega.agent_contract_support import canonical_digest

    names = [f"method{i}" for i in range(12)] + ["X" * 33]
    keys = tuple(canonical_digest({"symbol": name}) for name in names)
    collector = CheckCollector(tmp_path, "thread", "turn", "e" * 32, keys)
    params = _events(tmp_path, monkeypatch, "import example\nassert example." +
                     "().".join(names) + '() == 0, "1:normal"')
    collector.observe("item/started", params)
    collector.observe("item/completed", _complete(params))
    assert len(set(collector.result.mentions)) == 8
