from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from vega import git_read, project_config, project_config_preflight
from vega.cli_entrypoint import app
from vega.gate_runtime import GATE_ARTIFACTS, GateRuntime
from vega.project_config import check_project_config, render_project_config_check
from vega.reflect_runtime import ReflectRuntime


@pytest.mark.parametrize("broken", [False, True], ids=["unborn", "broken-ref"])
def test_change_config_distinguishes_unborn_head(tmp_path, broken):
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    if broken:
        ref = subprocess.check_output(["git", "symbolic-ref", "HEAD"], cwd=tmp_path, text=True).strip()
        target = tmp_path / ".git" / ref
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("e" * 40 + "\n", encoding="ascii")
    result = check_project_config(tmp_path, require_change_config=True)
    assert result.status == "failed"
    assert result.issues[0].code == ("invalid_project_config" if broken else "unborn_head")
    if not broken:
        assert "首次本地提交" in result.issues[0].message
        assert "vega config check --repo . --change" in result.issues[0].message


@pytest.mark.parametrize(
    ("content", "expected_commands"),
    [
        ("false", None),
        ("true", None),
        ("0", None),
        ("1", None),
        ('""', None),
        ('"text"', None),
        ("[]", None),
        ("[1]", None),
        ("", []),
        ("# 仅含注释\n", []),
        ("null", []),
        ("{}", []),
        ("version: 1\nverification:\n  commands: [echo ok]\n", ["echo ok"]),
    ],
)
def test_project_config_top_level_yaml_validation(
    tmp_path: Path,
    content: str,
    expected_commands: list[str] | None,
) -> None:
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    config_path = repo / ".vega.yaml"
    config_path.write_text(content, encoding="utf-8")
    _stage_paths(repo, ".vega.yaml")
    subprocess.run(
        ["git", "-c", "user.email=test@example.com", "-c", "user.name=Test",
         "commit", "-m", "保存配置测试样本"],
        cwd=repo, check=True, capture_output=True, text=True,
    )
    revision = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()

    result = check_project_config(repo)
    if expected_commands is None:
        assert result.status == "failed"
        assert [issue.code for issue in result.issues] == ["invalid_project_config"]
    else:
        assert result.status == "passed"
        assert result.verification_commands == expected_commands

    for tracked_only in (False, True):
        if tracked_only:
            # 让工作区内容与提交不同，证明固定版本读取没有退回工作区。
            config_path.write_text("version: 999\n", encoding="utf-8")
        if expected_commands is None:
            with pytest.raises(ValidationError) as exc_info:
                project_config.load_project_config(
                    repo, tracked_only=tracked_only, tracked_revision=revision,
                )
            assert exc_info.value.errors()[0]["type"] == "model_type"
        else:
            config = project_config.load_project_config(
                repo, tracked_only=tracked_only, tracked_revision=revision,
            )
            expected = project_config.ProjectConfig.model_validate(
                {"verification": {"commands": expected_commands}}
                if expected_commands else {}
            )
            expected.source_path = str(config_path.resolve())
            assert config == expected


@pytest.mark.parametrize(
    "placeholder",
    [
        "{{vega_other_temp}}",
        "{{vega_verification_temp_extra}}",
        "{{vega_}}",
    ],
)
def test_config_check_rejects_unknown_vega_verification_placeholder(
    tmp_path: Path,
    placeholder: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    repo.joinpath(".vega.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "verification:",
                "  commands:",
                f"    - echo '{placeholder}'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = check_project_config(repo)

    assert result.status == "failed"
    issues = [
        issue
        for issue in result.issues
        if issue.code == "unknown_verification_placeholder"
    ]
    assert len(issues) == 1
    assert placeholder in issues[0].evidence
    assert "{{vega_verification_temp}}" in issues[0].message


@pytest.mark.parametrize(
    "command",
    [
        "echo {{vega_verification_temp}}",
        (
            "python -c \"print('ok')\" "
            "{{vega_verification_temp}}/runs"
        ),
        (
            "python -m pytest "
            "--basetemp={{vega_verification_temp}}/runs "
            "-o cache_dir={{vega_verification_temp}}/cache"
        ),
        r"echo ^%VEGA_Q^% {{vega_verification_temp}}",
    ],
)
def test_config_check_allows_exact_verification_temp_placeholder(
    tmp_path: Path,
    command: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    repo.joinpath(".vega.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "verification:",
                "  commands:",
                f"    - {json.dumps(command)}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = check_project_config(repo)

    assert not any(
        issue.code == "unknown_verification_placeholder"
        for issue in result.issues
    )
    assert not any(
        issue.code == "unsafe_verification_temp_placeholder_context"
        for issue in result.issues
    )


@pytest.mark.parametrize(
    ("command", "shell_kind"),
    [
        ('echo "{{vega_verification_temp}}"', None),
        ("echo '{{vega_verification_temp}}'", None),
        ('echo "prefix {{vega_verification_temp}} suffix"', None),
        ("echo prefix{{vega_verification_temp}}", None),
        ("echo {{vega_verification_temp}}suffix", None),
        (r'echo \" {{vega_verification_temp}} \"', None),
        (r'echo ^"prefix" {{vega_verification_temp}}', None),
        pytest.param(
            r"echo %VEGA_Q% {{vega_verification_temp}} %VEGA_Q%",
            "cmd",
            id="cmd-dynamic-percent-expansion",
        ),
    ],
)
def test_config_check_rejects_unsafe_verification_temp_placeholder_context(
    tmp_path: Path,
    command: str,
    shell_kind: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if shell_kind is not None:
        monkeypatch.setattr(
            project_config,
            "current_verification_shell_kind",
            lambda: shell_kind,
        )
    repo = tmp_path / "repo"
    repo.mkdir()
    repo.joinpath(".vega.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "verification:",
                "  commands:",
                f"    - {json.dumps(command)}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = check_project_config(repo)

    assert result.status == "failed"
    assert any(
        issue.code == "unsafe_verification_temp_placeholder_context"
        for issue in result.issues
    )


@pytest.mark.parametrize(
    ("command", "accepted"),
    [
        ("echo 'grouped value'", False),
        ("echo left | findstr left", False),
        ('python -c "print(\'ok\')"', True),
    ],
)
def test_windows_config_check_rejects_unsafe_cmd_grouping_and_single_pipe(
    tmp_path: Path,
    command: str,
    accepted: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    repo.joinpath(".vega.yaml").write_text(
        "version: 1\nverification:\n  commands:\n"
        f"    - {json.dumps(command)}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(project_config, "current_verification_shell_kind", lambda: "cmd")

    result = check_project_config(repo)
    unsafe = [
        issue for issue in result.issues if issue.code == "unsafe_windows_verification_syntax"
    ]

    assert bool(unsafe) is not accepted
    assert (result.status == "passed") is accepted


def test_config_check_redacts_sensitive_command_and_evidence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fake_secret = "sk-config-fake-secret-123456"
    repo.joinpath(".vega.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "verification:",
                "  commands:",
                "    - |",
                f"      python -c \"print('{fake_secret}')\"",
                "      python -m pytest",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = check_project_config(repo)
    rendered = render_project_config_check(result)
    dumped = result.model_dump_json(indent=2)

    assert result.status == "failed"
    assert any(issue.code == "multiline_verification_command" for issue in result.issues)
    assert fake_secret not in rendered
    assert fake_secret not in dumped
    assert all(fake_secret not in issue.evidence for issue in result.issues)
    assert all(fake_secret not in command for command in result.verification_commands)
    assert "[REDACTED]" in rendered
    assert "[REDACTED]" in dumped

    for options in ([], ["--json"]):
        cli_result = CliRunner().invoke(
            app,
            ["config", "check", "--repo", str(repo), *options],
        )
        assert cli_result.exit_code == 1, cli_result.output
        assert "multiline_verification_command" in cli_result.output
        assert fake_secret not in cli_result.output
        assert "[REDACTED]" in cli_result.output
        if options:
            assert json.loads(cli_result.output)["status"] == "failed"


def test_config_check_warns_when_project_config_is_not_tracked(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    repo.joinpath(".vega.yaml").write_text(
        "version: 1\nverification:\n  commands:\n    - echo ok\n",
        encoding="utf-8",
    )

    result = check_project_config(repo)

    assert result.status == "passed"
    issue = next(
        issue
        for issue in result.issues
        if issue.code == "project_config_not_tracked"
    )
    assert issue.severity == "warning"
    assert issue.evidence == ".vega.yaml"


def test_config_check_warns_when_vega_runs_are_not_ignored(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)

    result = check_project_config(repo)

    issue = next(
        issue for issue in result.issues if issue.code == "vega_runs_not_ignored"
    )
    assert result.status == "passed"
    assert issue.severity == "warning"
    assert issue.evidence == "runs/"
    assert str(repo) not in issue.model_dump_json()


@pytest.mark.parametrize("ignore_path", [".gitignore", ".git/info/exclude"])
def test_config_check_accepts_locally_ignored_vega_runs(
    tmp_path: Path,
    ignore_path: str,
) -> None:
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    repo.joinpath(ignore_path).write_text(
        "runs/\n",
        encoding="utf-8",
    )

    result = check_project_config(repo)

    assert not any(
        issue.code == "vega_runs_not_ignored" for issue in result.issues
    )


def test_config_check_warns_when_only_some_run_artifacts_are_ignored(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    repo.joinpath(".gitignore").write_text(
        "runs/*/state.json\n",
        encoding="utf-8",
    )

    result = check_project_config(repo)

    assert any(
        issue.code == "vega_runs_not_ignored" for issue in result.issues
    )


_PYTEST_IMPORT_CASES = [
    ("original", "python -m pytest -o pythonpath=lib tests/src/test_demo.py", True),
    ("default", "python -m pytest -q", True),
    ("declared", "python -m pytest -q -o pythonpath=src", False),
    ("test_word", "pytest -k pythonpath tests/src/test_example.py", True),
    ("test_dir", "python -m pytest --override-ini=pythonpath=lib -q tests/src/", True),
    ("quoted", "python -m pytest -o 'pythonpath=src' -q", False),
    ("dot_src", "python -m pytest --override-ini=pythonpath=./src -q", False),
    ("env", "PYTHONPATH=src python -m pytest -q", False),
    ("other", "python -m unittest tests/src/test_example.py", False),
    ("wrong_value", "python -m pytest -q -o pythonpath=src2 tests/src/", True),
    ("hash_in_path", "pytest -o pythonpath=src#backup", True),
    ("env_pytest", "PYTHONPATH=src:vendor/pytest python -m pytest", False),
    ("assigned_again", "export PYTHONPATH=src; PYTHONPATH=lib; pytest", True),
    ("combined_flags", "PYTHONPATH=src python -Es -m pytest", True),
    ("multi_export", "export PYTHONPATH=src PYTHONWARNINGS=default && python -m pytest", False),
    ("unset", "export PYTHONPATH=src && unset PYTHONPATH && python -m pytest -o pythonpath=lib", True),
    ("pwd", 'PYTHONPATH="$PWD/src" python -m pytest', False),
    ("python_code", 'python -c "import pytest"', False),
    ("install", "python -m pip install pytest", False),
    ("echo", "echo pytest", False),
    ("uv", "uv run --frozen pytest -q", True),
    ("uv_flags", "uv run --frozen -q pytest", True),
    ("clean_env", "env -i pytest", True),
    ("incomplete", 'pytest -o pythonpath="src', True),
    ("combined_module", "python -Bm pytest -q", True),
    ("literal_pwd", "PYTHONPATH='$PWD/src' python -m pytest", True),
    ("wrapper", "timeout 30 poetry run python3.12 -m pytest # -o pythonpath=src", True),
    ("env_unset", "export PYTHONPATH=src && env -u PYTHONPATH pytest", True),
    ("last_override", "pytest -o pythonpath=src --override-ini=pythonpath=lib", True),
    ("isolated", "PYTHONPATH=src python -IBm pytest", True),
    ("ini_list", 'python -I -m pytest --override-ini "pythonpath=lib ./src"', False),
    ("pipeline", "export PYTHONPATH=src | pytest", True),
    ("wrapped_env", "timeout 30 env PYTHONPATH=lib python -m pytest", True),
    ("two_calls", "PYTHONPATH=src pytest && pytest", True),
    ("no_execution", "python -c \"from pathlib import Path; Path('ran').touch()\"", False),
]
_MIXED_COMMANDS = [command for _, command, _ in _PYTEST_IMPORT_CASES[:6]]


@pytest.mark.parametrize(
    ("shell", "src_layout", "commands", "missing"),
    [
        *[pytest.param("posix-sh", True, [command], [1] if warn else [], id=name)
          for name, command, warn in _PYTEST_IMPORT_CASES],
        pytest.param("posix-sh", True, _MIXED_COMMANDS, [1, 2, 4, 5], id="mixed"),
        pytest.param("posix-sh", False, _MIXED_COMMANDS, [], id="no_src"),
        pytest.param("cmd", True, [
            r".venv\Scripts\pytest.exe -q", r"python -m pytest -o pythonpath=.\src",
            r'set "PYTHONPATH=vendor;.\src" && pytest',
            "py -m pytest", r'set "PYTHONPATH=.\src;vendor" && python -m pytest',
            r'set "PYTHONPATH=src" && python -E -m pytest', "set PYTHONPATH=src && pytest",
            "SET PYTHONPATH=src&& python -m pytest",
        ], [1, 4, 6, 7], id="windows"),
    ],
)
def test_config_check_warns_when_pytest_src_import_path_is_unspecified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str,
    src_layout: bool, commands: list[str], missing: list[int],
) -> None:
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    monkeypatch.chdir(repo)
    if (shell == "cmd") != (os.name == "nt"):
        monkeypatch.setattr(project_config, "current_verification_shell_kind", lambda: shell)
        monkeypatch.setattr(project_config_preflight, "_is_windows_environment", lambda: shell == "cmd")
    elif shell == "cmd":
        # 只在空环境执行固定探针，用括号保留变量尾空格，不运行项目命令。
        for space in ("", " "):
            output = subprocess.check_output(
                ["cmd.exe", "/d", "/v:on", "/c", f"set PYTHONPATH=src{space}&& echo [!PYTHONPATH!]"],
                env={}, text=True, timeout=5,
            )
            assert output.splitlines() == [f"[src{space}]"]
    if src_layout:
        repo.joinpath("setup.cfg").write_text("[metadata]\nname = demo\n", encoding="utf-8")
        package = repo / "src" / "demo"
        package.mkdir(parents=True)
        package.joinpath("__init__.py").touch()
    repo.joinpath(".vega.yaml").write_text(
        json.dumps({"version": 1, "verification": {"commands": commands}}), encoding="utf-8",
    )
    _stage_paths(repo, ".vega.yaml")

    result = check_project_config(repo)

    assert not (repo / "ran").exists()
    assert result.status == "passed"
    warnings = [(issue.severity, issue.evidence) for issue in result.issues
                if issue.code == "pytest_src_import_path_unspecified"]
    locations = ", ".join(f"verification.commands[{index}]" for index in missing)
    assert warnings == ([("warning", locations)] if missing else [])


def test_config_check_warns_when_windows_autocrlf_is_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    repo.joinpath(".vega.yaml").write_text(
        "version: 1\nverification:\n  commands:\n    - echo ok\n",
        encoding="utf-8",
    )
    _stage_paths(repo, ".vega.yaml")
    monkeypatch.setattr(
        project_config_preflight,
        "_is_windows_environment",
        lambda: True,
    )
    subprocess.run(
        ["git", "config", "core.autocrlf", "true"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )

    result = check_project_config(repo)

    assert result.status == "passed"
    assert any(issue.code == "windows_autocrlf_enabled" for issue in result.issues)

    subprocess.run(
        ["git", "config", "core.autocrlf", "false"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    corrected = check_project_config(repo)

    assert not any(
        issue.code == "windows_autocrlf_enabled"
        for issue in corrected.issues
    )


def test_config_check_skips_optional_preflight_when_git_read_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    repo.joinpath(".vega.yaml").write_text("version: 1\n", encoding="utf-8")

    def fail_git_read(*args, **kwargs):
        raise OSError("git unavailable")

    monkeypatch.setattr(project_config_preflight, "run_git_capture", fail_git_read)

    result = check_project_config(repo)

    assert result.status == "passed"
    assert not any(
        issue.code.startswith(("project_config_", "pytest_src_", "windows_"))
        for issue in result.issues
    )


def test_config_check_fails_when_git_security_configuration_is_invalid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    repo.joinpath(".vega.yaml").write_text("version: 1\n", encoding="utf-8")

    def fail_git_security_check(*args, **kwargs):
        raise RuntimeError("safe.directory mismatch")

    monkeypatch.setattr(
        project_config_preflight,
        "run_git_capture",
        fail_git_security_check,
    )

    result = check_project_config(repo)

    assert result.status == "failed"
    assert any(issue.code == "repository_preflight_failed" for issue in result.issues)


def test_git_config_read_does_not_fallback_after_repository_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        git_read,
        "run_git_capture",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=["git", "config"],
            returncode=128,
            stdout=b"",
            stderr=b"fatal",
        ),
    )

    def reject_fallback(*args, **kwargs):
        pytest.fail("repository Git error must not fall back to lower precedence")

    monkeypatch.setattr(git_read, "_read_scoped_git_config", reject_fallback)

    assert git_read.read_git_config_value(tmp_path, "core.autocrlf") is None


@pytest.mark.parametrize(
    "pattern",
    [
        "../outside.py",
        "/absolute.py",
        "C:/outside.py",  # repo-path-policy: allow-test-fixture
        r"src\windows-style.py",
        "tests//double-slash.py",
        "safe\u202e.py",
        "src/sk-abcdefghijkl.py",
    ],
)
def test_config_check_rejects_unsafe_scope_patterns(tmp_path: Path, pattern: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    repo.joinpath(".vega.yaml").write_text(
        "\n".join(
            [
                "version: 1",
                "scope:",
                "  allowed_paths:",
                f"    - '{pattern}'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = check_project_config(repo)

    assert result.status == "failed"
    assert [issue.code for issue in result.issues] == ["invalid_project_config"]
    assert "allowed_paths" in result.issues[0].evidence


def test_gate_invalid_config_writes_redacted_failed_terminal_run(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    repo = tmp_path / "repo"
    _init_changed_git_repo(repo)
    fake_secret = "sk-gate-config-fake-secret-123456"
    config_path = repo / ".vega.yaml"
    config_text = (
        "\n".join(
            [
                "version: 1",
                "verification:",
                "  commands:",
                "    - |",
                f"      python -c \"print('{fake_secret}')\"",
                "      python -m pytest",
            ]
        )
        + "\n"
    )
    config_path.write_text(config_text, encoding="utf-8")
    workspace.mkdir()
    test_log = workspace / "tests.log"
    test_log.write_text("1 passed\n", encoding="utf-8")
    reflect_run = ReflectRuntime(workspace).run(repo, test_log=test_log)

    gate_run = GateRuntime(workspace).run(repo, reflect_run.name)

    state = json.loads(gate_run.joinpath("state.json").read_text(encoding="utf-8"))
    result = json.loads(gate_run.joinpath("gate-result.json").read_text(encoding="utf-8"))
    trace_events = [
        json.loads(line)
        for line in gate_run.joinpath("trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    combined_artifacts = "\n".join(
        gate_run.joinpath(name).read_text(encoding="utf-8")
        for name in GATE_ARTIFACTS
    )

    assert all(gate_run.joinpath(name).is_file() for name in GATE_ARTIFACTS)
    assert state["status"] == "failed"
    assert state["current_step"] == "project_config_invalid_failed"
    assert state["artifacts"] == GATE_ARTIFACTS
    assert result["status"] == "failed"
    assert result["code"] == "project_config_invalid"
    assert result["config_check"]["status"] == "failed"
    assert any(
        issue["code"] == "multiline_verification_command"
        for issue in result["config_check"]["issues"]
    )
    assert trace_events[-1]["event"] == "run_finished"
    assert trace_events[-1]["status"] == "failed"
    assert "multiline_verification_command" in gate_run.joinpath("eval.md").read_text(
        encoding="utf-8"
    )
    assert "Vega Config Check" in gate_run.joinpath("gate-report.md").read_text(
        encoding="utf-8"
    )
    assert config_path.read_text(encoding="utf-8") == config_text
    assert fake_secret not in combined_artifacts
    assert "[REDACTED]" in combined_artifacts


def _init_changed_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    subprocess.run(
        ["git", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "core.autocrlf", "false"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    repo.joinpath("README.md").write_text(
        "# Demo\n",
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(
        ["git", "add", "--", "README.md"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=Test",
            "commit",
            "-m",
            "init",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    repo.joinpath("README.md").write_text(
        "# Demo\nchanged\n",
        encoding="utf-8",
        newline="\n",
    )


def _stage_paths(repo: Path, *paths: str) -> None:
    subprocess.run(
        ["git", "add", "--", *paths],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
