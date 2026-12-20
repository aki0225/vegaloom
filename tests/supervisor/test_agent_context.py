from __future__ import annotations

import pytest

from vega.agent_context import compile_task_brief
from vega.agent_contract import AgentPlan, AgentWorkItem, approve_plan


@pytest.mark.parametrize("same_goal", [True, False])
def test_task_brief_preserves_all_required_facts(same_goal: bool) -> None:
    goal = "保留全部已确认事实。" * 25
    objective = goal if same_goal else goal.replace("事实", "事 实", 1)
    facts = [f"已确认事实 {index:02d}" for index in range(1, 14)]
    plan = approve_plan(
        AgentPlan(
            task_id="task-context-completeness",
            user_goal=goal,
            observed_facts=facts,
            work_items=[
                AgentWorkItem(
                    work_item_id="W1",
                    objective=objective,
                    allowed_paths=["src/example.py"],
                    verification=["python -m pytest tests/test_example.py -q"],
                    external_side_effects="none",
                )
            ],
        ),
        actor="human",
        approved_at="2026-08-20T00:00:00+00:00",
    )

    brief = compile_task_brief(
        plan=plan,
        work_item_id="W1",
    )

    assert brief.content.count(goal) == 1
    assert f"W1: {objective}" in brief.content and "src/example.py" in brief.content
    assert "已确认事实 13" in brief.content
    assert "## 批准时观察事实（可能已被前序修改改变）" in brief.content
    assert "其余" not in brief.content
    assert "外部副作用声明：none" in brief.content
    assert "## 验证要求\n\n- python -m pytest tests/test_example.py -q" in brief.content
    assert "## Worker 最小自检" not in brief.content

    current = compile_task_brief(
        plan=plan,
        work_item_id="W1",
        confirmed_facts=["当前代码已完成前序修改"],
    )
    assert "## 当前已确认事实" in current.content
    assert "当前代码已完成前序修改" in current.content
    assert "## 批准时观察事实" not in current.content


@pytest.mark.parametrize("goal", ["分两步调整字符串工具", "先调整 normalize_name"])
def test_task_brief_separates_current_and_later_work_items(goal: str) -> None:
    draft = AgentPlan(
        task_id="task-context-work-item-boundary",
        user_goal=goal,
        success_conditions=["两个字符串行为最终都符合要求"],
        work_items=[
            AgentWorkItem(
                work_item_id="W1",
                objective="先调整 normalize_name",
                allowed_paths=["src/text_tools.py"],
                verification=["python -m pytest tests/test_text_tools.py -q"],
                external_side_effects="none",
            ),
            AgentWorkItem(
                work_item_id="W2",
                objective="再调整 is_blank",
                allowed_paths=["src/text_tools.py"],
                verification=["python -m pytest tests/test_text_tools.py -q"],
                external_side_effects="none",
            ),
        ],
    )
    payload = draft.model_dump(mode="json")
    payload.update(
        {
            "approved": True,
            "approved_at": "2026-08-25T00:00:00+00:00",
            "approved_by": "human",
            "approved_digest": draft.expected_approval_digest(),
        }
    )
    plan = AgentPlan.model_validate(payload)

    brief = compile_task_brief(plan=plan, work_item_id="W1")

    assert f"- {goal}\n" in brief.content
    assert "## 当前 Work Item（本轮唯一修改目标）" in brief.content
    assert "- W1: 先调整 normalize_name" in brief.content
    assert "## 其他未完成 Work Item（本轮不处理）" in brief.content
    assert "- W2: 再调整 is_blank" in brief.content
    assert "## 最终合同条件（全部 Work Item 完成后判断）" in brief.content
    assert "即使后续事项位于相同文件，也不要提前实现" in brief.content


_CHECKS = ("python -m pytest tests/test_quota.py -q", "git diff --check")
_TEMP = "python -m pytest --basetemp={{vega_verification_temp}}/pytest"


@pytest.mark.parametrize(("gate", "worker", "local"), [
    pytest.param(_CHECKS, _CHECKS, (), id="same"),
    pytest.param(_CHECKS, _CHECKS[::-1], _CHECKS[::-1], id="reordered"),
    pytest.param(_CHECKS, _CHECKS[:1], _CHECKS[:1], id="subset"),
    pytest.param((*_CHECKS, _TEMP), (_TEMP, _CHECKS[0]), _CHECKS[:1], id="mixed"),
    pytest.param((_TEMP,), (_TEMP,), (), id="runtime-only"),
    pytest.param(_CHECKS, (), (), id="no-worker-checks"),
    pytest.param((), (), (), id="both-empty"),
])
def test_change_run_task_brief_separates_worker_self_check_from_gate(
    gate: tuple[str, ...], worker: tuple[str, ...], local: tuple[str, ...],
) -> None:
    plan = approve_plan(
        AgentPlan(
            task_id="task-context-verification-boundary",
            user_goal="修复配额并完成完整回归",
            work_items=[
                AgentWorkItem(
                    work_item_id="W1",
                    objective="修复配额计算",
                    allowed_paths=["src/quota.py", "tests/test_quota.py"],
                    verification=list(gate),
                    external_side_effects="none",
                )
            ],
        ),
        actor="human",
        approved_at="2026-08-29T00:00:00+00:00",
    )

    brief = compile_task_brief(
        plan=plan,
        work_item_id="W1",
        worker_verification=worker,
    )

    _, _, checks = brief.content.partition("## Worker 最小自检\n\n")
    worker_text, _, gate_text = checks.partition("## Vega 确定性 Gate（Candidate 冻结后执行）\n\n")
    gate_lines = gate_text.partition("## 风险提示")[0].strip().splitlines()
    assert gate_lines == [f"- {cmd}" for cmd in gate or ("未声明",)]
    commands = [line.removeprefix("- ") for line in worker_text.splitlines()]
    assert [cmd for cmd in commands if cmd in gate] == list(local)
    if not worker:
        assert worker_text.strip() == "- 未声明"
    if worker == gate and gate:
        assert "最小行为复现" in worker_text and "必要验收" in worker_text
        assert "独立检查" in worker_text and "不重复执行" in worker_text
        assert all(brief.content.count(cmd) == 1 for cmd in gate)
    if _TEMP in gate:
        assert "仅由控制器执行" in worker_text
        assert "猜测路径" in worker_text and "自建临时目录" in worker_text
        assert brief.content.count(_TEMP) == 1
    if local:
        assert "无法安全隔离" in worker_text and "未跑" in worker_text and "原因" in worker_text


def test_regression_target_requires_writable_scope_and_whole_file_selection(tmp_path):
    from vega.agent_context import regression_target
    from vega.project_config import ProjectConfig

    path = "tests/test_quota.py"
    target = tmp_path / path
    target.parent.mkdir()
    target.touch()
    command = "python -B -m pytest -p no:cacheprovider -v -s --disable-warnings --tb=short tests"
    config = ProjectConfig()
    config.scope.allowed_paths = ["src/**", path]
    config.verification.commands = [command]
    item = AgentWorkItem(work_item_id="W1", objective="修复", allowed_paths=[path], verification=[command])
    assert regression_target(tmp_path, config) == regression_target(tmp_path, config, item) == path
    assert regression_target(tmp_path, config, item.model_copy(update={"allowed_paths": ["src/x.py"]})) is None
    assert regression_target(tmp_path, config, item.model_copy(update={"verification": []})) is None
    for other in ("pytest tests2", "pytest tests -k old", f"pytest {path}::test_old",
                  f"pytest --ignore {path}", f"echo pytest {path}", f"pytest {path} && false",
                  "pytest tests-p no:cacheprovider /test_quota.py", f"pytest tests/../other {path}"):
        config.verification.commands = [other]
        assert regression_target(tmp_path, config) is None
    config.verification.commands = [f"pytest {path} -p no:cacheprovider"]
    assert regression_target(tmp_path, config) == path
    config.verification.commands = [command]
    config.risk.high_paths = ["tests/**"]
    assert regression_target(tmp_path, config) is None
    config.risk.high_paths = []
    (target.parent / "test_other.py").touch()
    config.scope.allowed_paths.append("tests/test_other.py")
    assert regression_target(tmp_path, config) is None
    config.scope.allowed_paths.pop()
    config.approval.bounded.baseline_check = (
        "python -I -B -m pytest --junitxml={{vega_verification_temp}}/cases.xml tests/test_quota.py::test_old"
    )
    assert regression_target(tmp_path, config) is None
    config.approval.bounded.baseline_check = None
    config.scope.forbidden_paths = ["tests/**"]
    assert regression_target(tmp_path, config) is None
    config.scope.forbidden_paths = []
    config.budget.max_changed_files = 1
    assert regression_target(tmp_path, config) is None
    config.budget.max_changed_files = 2
    config.approval.bounded.enabled = True
    config.approval.bounded.allowed_paths = ["src/**"]
    assert regression_target(tmp_path, config) is None
    config.approval.bounded.allowed_paths.append(path)
    assert regression_target(tmp_path, config) == path
    config.budget.max_new_files = 0
    target.unlink()
    assert regression_target(tmp_path, config) is None
