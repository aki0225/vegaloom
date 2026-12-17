# 使用说明

本文对应 v0.7.3；安装前请确认对应 Release 已提供资产，见
[GitHub Release](https://github.com/aki0225/vegaloom/releases/tag/v0.7.3)，能力与限制见[当前发布说明](RELEASE-NOTES-0.7.3.md)。
旧 Run 只能查看、停止或可信交接，不能原地继续执行。升级前先按
[发布说明](RELEASE-NOTES-0.6.0.md#升级前先看)处理未完成任务。

## 1. 准备

先按 [README 快速开始](../README.md#快速开始) 安装 Vega。自然语言入口还需要在目标项目提交
`.vega.yaml`，登记并实际跑通验证命令。以下预检对应自然语言入口，在目标 Git 仓库根目录执行：

```powershell
vega capabilities
vega config check --repo . --change
```

使用 Claude Code 时，预检和首次执行都加 `--provider claude`。`config check --change`
只检查已提交配置、仓库准备状态和所选 CLI 是否存在，不运行测试或验证登录态。

pytest 固定验证应使用 Runtime 独占临时目录，例如：
```text
python -m pytest tests/test_example.py --basetemp={{vega_verification_temp}}/pytest -o cache_dir={{vega_verification_temp}}/cache
```
`{{vega_verification_temp}}` 由 Runtime 按本次验证展开，不由 Worker 直接执行。
仅对使用该占位符的命令，Runtime 将 `VEGA_VERIFICATION_TEMP`、`TMPDIR`、`TEMP` 和 `TMP`
设为当前命令的独占目录。Python 的 `tempfile` 和继承这些变量的子进程默认使用该目录，宿主环境保持不变。
Worker 必要的局部自检应使用自己的独立临时目录，不复用或清理正式门禁目录。

Codex 宿主接入可选：`vega adapters init codex --repo .` 生成
`.agents/skills/vega-agent/SKILL.md`。已有同名文件默认保留；升级 Vega 后核对定制内容，
确认可以覆盖时再加 `--force`。普通终端使用可以跳过。

## 2. 日常主路径

进入目标 Git 仓库后，用带目标的命令新建任务，不带目标则继续当前唯一未完成的任务：

```powershell
vega change "导出按钮点击后没有反应"
vega change                 # 继续当前任务，不传新目标
vega status
vega explain
```

`vega change` 会自动串起 Planning、Contract、人工批准、Provider、Verification、Risk、
Reviewer 和 Finish。省略文本时，它继续当前仓库唯一未完成的 ChangeRun；没有活动任务时，
如果只有一个有效 Task Card，会先请求确认再恢复。多个未完成任务、多个 Task Card、损坏记录
或无法证明归属时拒绝猜测。`status` 展示当前阶段、会话、Diff、门禁和下一步，`explain`
只读解释当前决定、已确认事实、未知项和安全动作；两者都可用 `--run`、`--full` 或 `--json`
进行显式排障，不调用模型、不重新验证、不修改状态。

`change` 默认在交互式终端请求人工批准。Provider 请求的脱敏摘要会显示在同一终端；如果
协调状态没有足够的完整原始目标或权限上下文来安全判断，Vega 会 fail-closed，停止自动推进
并转到高级命令或 Provider 原生会话。**同终端可见不等于同终端自动批准**；复杂、敏感或无法
分类的请求不能只凭摘要接受。

### 2.1 高级：拆开调查、批准和执行

长操作默认在终端显示进度。需要机器读取最终结果时，可用
`vega change --run <run_id> --json --progress`：stdout 仍只有最终 JSON，stderr
显示环境准备、实现、项目验证和独立审查的已知事件及耗时。周期性“运行中”仅表示等待，
不代表取得新进展或验证通过；“等待人工响应”不会自动批准，也不会在 JSON 模式读取 stdin。
不加 `--progress` 的 `--json` 保持静默进度行为。

环境准备失败时，`status --run <run_id>` 的下一步会显示失败命令序号、执行终态与退出码，
并列出实际存在的记录/日志路径（相对该 Run 目录）。日志位置不代表内容已验证；请先查记录
核对环境，再由人工决定后续。准备失败不启动 Worker、不自动重试，也不保证再次 `change` 可重跑。

执行中，当前工作项漏列合同内文件时，`change` 可依据机器范围证据自动补全文件清单并继续，
同时保留失败历史、原合同和尝试预算。涉及其他工作项、授权扩张或证据不可信时仍停止。
明确的 `acceptance_missing` 可用 `change --run <run-id> --acceptance-file acceptance/checks.json`
补交验收材料；补验阶段只重跑原 Candidate 的门禁，通过后自动推进已授权的后续工作。

在 Codex 主会话中调用 `$vega-agent`，或从 Codex、Claude Code、普通终端直接使用 CLI。
只要根因、范围或验收仍有一项不明确，就先建立只读 Planning ChangeRun：

```powershell
vega start --repo <target-repo> --text "导出按钮点击后没有反应"
vega change --run <run_id> --timeout 900 --json
```

Vega 在固定 Git revision 的受管 Worktree 中调查，输出：

```text
runs/<run_id>/planning-proposal.json
runs/<run_id>/planning-proposal.md
runs/<run_id>/change-contract.json
runs/<run_id>/execution-plan.json
runs/<run_id>/plan-card.md
```

Proposal 区分事实、假设、未决问题、建议范围和验证建议，并保留来源引用。随后，同一次
`change --json` 调用确定性 Contract Compiler：

1. 重新校验 Proposal、固定 source revision 和 Planning 上下文；
2. 只接受 `.vega.yaml` 已登记的验证命令；
3. 检查候选路径、风险声明和文件/命令预算；
4. 生成未批准的 Change Contract、Execution Plan 和 Plan Card；
5. 停在 `awaiting_approval`。

路径越界、未知验证、高风险声明缺失或 source revision 漂移时，状态进入 `needs_human`，
不会创建合同或启动 Worker。编译通过后先读取 `plan-card.md`，再批准：

```powershell
vega approve --run <run_id> --actor human
vega change --run <run_id> --timeout 900
```

## 3. 使用显式 Contract 创建 ChangeRun

目标、范围和验证已经明确时，可以跳过只读调查。保持在保存 `runs/` 的 Vega workspace
中执行：

```powershell
vega start --repo <target-repo> `
  --contract <change-contract.json> `
  --execution-plan <execution-plan.json>
```

Vega 会：

- 校验 Contract 与 Plan；
- 绑定目标仓库和基线 revision；
- 创建本地任务分支与隔离 Worktree；
- 写入初始 State、Trace、Task Brief 和 Checkpoint；
- 停在 `awaiting_approval`。

查看状态：

```powershell
vega status --run <run_id>
vega status --run <run_id> --json
```

## 4. 批准并运行

默认由人检查 Plan Card：

```powershell
vega approve --run <run_id> --actor human
vega change --run <run_id> --timeout 900
```

仓库维护者也可以为重复、低风险任务预先配置：

```yaml
approval:
  bounded:
    enabled: true
    policy_id: docs-and-tests-v1
    allowed_paths:
      - docs/**
      - tests/**
    max_changed_files: 4
    max_work_items: 2
    max_repair_rounds: 1
    max_auto_replans: 0
```

配置必须进入 Git。调用方还要显式选择：

```powershell
vega change --run <run_id> --timeout 900 --approval bounded
```

这条命令只在以下条件全部成立时批准并继续 Worker：

- Contract 与每个 Work Item 都列出具体文件；
- Verification 已在 `.vega.yaml` 登记；
- 没有未决问题、高影响副作用或人工风险规则命中；
- 文件、Work Item、Repair 和 Replan 预算没有越界；
- 当前 Workspace 与策略仍和 Planning 基线一致。

任一条件不满足，状态仍是 `awaiting_approval`，状态卡说明原因。可以改用人工批准，也可以重新
调查和修订任务。策略或 Contract 变化会使已有 bounded 批准失效；后续验证、Reviewer 和最终
人工 Git 交付没有捷径。

`change` 会连续推进合同允许的 `next` 和 `repair`，直到：

- 全部 Work Item 完成；
- 需要新的批准；
- 需要人工处理；
- 达到预算；
- 被暂停、停止或中断。

单次 Worker 或 Reviewer timeout 为 60～3600 秒。默认使用 Codex；首次执行可选 Claude Code：

```powershell
vega change --run <run_id> --provider claude --timeout 900
```

同一 ChangeRun 会沿用已经建立的 Provider Session。显式传入另一个 Provider 会被拒绝，避免
Planning、Worker 和恢复阶段意外落到不同会话。一次性短会话：

```powershell
vega change --run <run_id> --timeout 900 --fresh-session
```

当前 Provider 不可用时默认报错，不会静默切换到另一个 Provider 或 fresh session。

Codex Worker 保持单 Writer，不支持派生子代理。项目若强制子角色工作流，需人工决定兼容方式；
Worker 应报告规则冲突，不得自行切换为 inline，也不能用 Vega 只读 Reviewer 代替可写检查角色。
这不是自动规则冲突检测，不能仅凭提示词保证模型遵守。

## 5. 看进度

```powershell
vega status
vega explain
```

日常入口省略 `--run` 时优先按当前 Git 仓库选择唯一未完成 ChangeRun；没有活动任务时显示最近
更新的终态 Run。需要完整状态或脚本消费时：

```powershell
vega status --run <run_id> --full
vega explain --run <run_id> --full
vega status --run <run_id> --json
```

高级排障还可以持续观察安全事件：

```powershell
vega watch --run <run_id> --follow
vega latest
```

状态卡包含：

- 当前阶段和 Work Item；
- Worker / Reviewer Thread、owner、Turn 和压缩次数；
- 当前 child 与 Git 变更；
- Verification、Risk 和 Reviewer；
- 待发送 Steer、待响应请求；
- Checkpoint、证据健康和允许动作。

`watch` 只显示事件名和耗时。完整 stdout、stderr、模型正文和命令参数不进入事件流。

## 6. Steer

方向需要补充但合同没变：

```powershell
vega steer --run <run_id> `
  --role worker `
  --text "补充检查重复提交和失败回滚"
```

`--role reviewer` 会选择最近的 Reviewer Session，也可以传完整角色名。

Codex Turn 运行中，Steer 在安全事件边界发送；Turn 尚未开始时，它会附加到下一次输入。
Claude Code V1 只支持后一种方式：排队后在下一 Turn 发送，状态卡不会把它标成中途送达。
Steer 超过 8 KiB、目标由人工接管或 Session 不存在时拒绝。

## 7. 响应 Codex App Server 请求

`vega change` 会在当前终端显示待处理请求的脱敏摘要，但不会把摘要当成完整授权事实。
命令或文件请求缺少目标路径、权限上下文或策略增量时，控制器会停止当前 attempt，并把这条
pending 标记为 closed。此时先用 `status` / `explain` 对账，再按需要 `recover`、`takeover`
或创建新 attempt；停止后的请求不能再用 `respond` 补写。

以下是排障用响应协议，要求请求仍有活动 owner、Thread 和 Turn。`change` 已关闭的请求
不能再响应；需要完整原始上下文时转原生会话。Vega 会重新校验权限和 request binding。

命令或文件审批：

```powershell
vega respond --run <run_id> `
  --interaction <request_id> `
  --decision accept
```

可用决定：

```text
accept
accept-session
decline
cancel
```

`accept-session` 由 Provider 的会话级审批缓存解释，只对后续匹配请求生效。命令类型、权限或
策略范围不同，Codex 仍会再次询问；Vega 不在本地扩大这份授权。
App Server 不能安全分类命令时，状态卡显示“未分类命令执行”，并要求先接管原生会话确认；
Vega 不会把原始命令或参数复制进协调状态来换取更详细的摘要。

权限、工具用户输入和 MCP elicitation 使用 JSON：

```powershell
vega respond --run <run_id> `
  --interaction <request_id> `
  --input <response.json>
```

请求类型分别要求：

- 权限：`{"permissions": {...}}`
- 工具输入：`{"answers": {...}}`
- MCP：`{"action": "accept|decline|cancel", ...}`

响应中检测到敏感信息时 Vega 拒绝落盘。改用原生会话接管。

Claude Code Provider 使用固定工具白名单和非交互权限模式，不生成这类待响应请求。

## 8. 原生会话接管

```powershell
vega takeover --run <run_id> --role worker --reason "需要人工处理登录"
```

Vega 先请求停止活动 Turn，确认终态后把 Thread owner 改为 `human`，并显示：

```text
codex resume <thread_id>
```

Claude Code Session 对应显示：

```text
claude --resume <session_id>
```

如果接管时 Session 原本空闲、没有 active Writer binding，且人工没有改 Workspace，可以交还：

```powershell
vega reclaim --run <run_id> --role worker
```

活动 attempt 被接管时会保留中断的 Writer binding，不能直接 `reclaim`。人工处理完成后先走
`recover` 做现场对账，或生成 Handoff / 新 ChangeRun。人工已经改过代码时同样先核对 Git 和
外部副作用，不能把人工改动静默归因给旧 Worker。

## 9. Revision

根因、实现步骤或候选文件变化，但仍在原合同内：

```powershell
vega revise --run <run_id> `
  --contract <current-contract.json> `
  --execution-plan <execution-plan-v2.json>
```

Contract 内容未变时，Plan revision 可以自动采用。Contract 内容变化时，状态回到
`awaiting_approval`：

```powershell
vega approve --run <run_id> --actor human
vega change --run <run_id>
```

实际 Diff 越界、命中未授权风险或预算耗尽时，即使提议文件写得合法也不会自动采用。

## 10. 只重跑验证

依赖准备不要交给 Worker 反复尝试。需要时在任务开始前登记并提交项目配置，例如：

```yaml
verification:
  prepare_commands:
    - npm ci --ignore-scripts
  commands:
    - npm test
```

这里的命令只是 Node 项目示例，必须按项目实际情况配置。Vega 将准备命令编入合同并请求
人工批准，在首次 Worker 前执行一次；有准备命令的任务不能使用 bounded 批准。
安装失败、停止或退出未确认时保留现场，后续 `change` 不会重复安装。准备成功也不会代替测试。

先查看 `explain` 的安全动作。已完成必要的验证修订并批准时，继续原任务：

```powershell
vega change --run <run_id>
```

符合验证恢复资格时，`change` 复用当前 Diff 和原 Worker 证据，重跑 Verification、Risk 和
Reviewer。源码、未跟踪文件、Git 控制状态或 Candidate 变化时拒绝，不回退到新的 Worker。

验证命令需要变化时，先按上一节修订 Execution Plan；涉及 Contract 的固定验证要求时须重新
批准。直接修改 `.vega.yaml` 不构成授权；`change` 也不是跳过现场核对的万能继续按钮。

### 10.1 Reviewer 超时自动恢复一次

Core Work Item Reviewer 明确返回 `timed_out`，且当前 Candidate、Workspace、Contract、Plan、
Verification、Risk、预算、无外部副作用和 Reviewer 进程终态都能重新证明时，`vega change`
主路径会调用现有验证恢复流程一次。恢复使用新的独立 Reviewer Session，复用原 Candidate 和
child，完整重跑 Verification、Risk 和 Reviewer，不启动新的 Coding Worker。

以下情况不会自动恢复，直接保持 `needs_human`：第二次 Reviewer timeout、`error`、`stopped`、
终止未确认、最终集成 Reviewer，或任一绑定、证据、预算和 Workspace 前提不一致。用
`vega status` / `vega explain` 查看原因代码和安全下一步。

## 11. Worker 异常

Worker 超时、断网、429、Provider 5xx、终端关闭或进程消失后，先确认旧进程状态，再准备：

```json
{
  "reason": "Worker 在 Turn 中断后没有可信终态",
  "workspace_explained": true,
  "external_side_effects": "none",
  "actor": "human",
  "evidence_refs": []
}
```

执行：

```powershell
vega recover --run <run_id> --input <recovery.json>
```

规则：

- 旧进程仍活着：拒绝新 Writer；
- Workspace 未变且操作未开始：允许恢复；
- partial Diff 可解释、无外部副作用：保留现场并继续；
- Workspace 不清楚或外部副作用 unknown：`needs_human`；
- 数据库、支付、部署和外部 API 未知副作用不自动重放。

人工核对未知副作用后：

```powershell
vega adjudicate --run <run_id> --input <adjudication.json>
```

## 12. 暂停、停止和本机恢复

```powershell
vega pause --run <run_id> --reason "等待接口确认"
vega resume --run <run_id>

vega stop --run <run_id> --reason "任务取消"
```

`pause` 只在没有活动 Writer 时生效。`stop` 不回滚代码或删除 Artifact。

Worker 沙箱与宿主可能使用不同的依赖缓存。实现完成后，Worker 可以如实说明测试未运行，
把代码交给控制器执行已批准的验证命令；无需为了缺少测试工具反复安装或重新调查。
未完成的实现和未知副作用仍会停止。

对执行协议 2 的 Run，若上一 Worker 已结束、Core 尚未启动，且因环境问题停在 `needs_human`：

1. 在状态卡指出的受管 Worktree 准备原有依赖。不要修改锁文件、合同或验证配置。
2. 执行 `vega stop --run <run_id> --reason "核对环境准备后的现场"`，记录当前现场；
   若有漂移，仍保持阻断，不会自动认定安全。
3. 核对旧进程与实际操作，在 Run 内保存核对依据，通过 `vega adjudicate` 提交人工副作用
   裁决。`external_side_effects=none` 必须有依据，不能照抄示例当确认。
4. 执行 `vega resume --run <run_id>`，再执行 `vega change --run <run_id>`。

这条路径保留原 Run、WIP 和失败尝试，不重置 attempt 预算。恢复只重启调度，随后仍需冻结
Candidate 并通过所有门禁；已产生 Core 结果的任务由 `change` 选择原有修复或验证重试路径。
`resume` 仅接受当前批准、现场未再漂移、无活动 Writer、无外部副作用的 safe Checkpoint。
已发布 Handoff 的旧 Run 不能本机恢复，必须从 Task Card 接手。

## 13. 换机器

在现场可解释、没有活动 Writer 时：

```powershell
vega handoff --run <run_id> --reason "换机器继续"
```

`handoff` 生成 Task Card 和本机 Resume Capsule，不替用户提交或推送任务分支。人工：

1. 检查任务分支上的 WIP 和 Task Card；
2. commit；
3. push；
4. 在新机器拉取同一分支；
5. 进入仓库后恢复：

```powershell
vega resume --repo .
```

也可以显式指定 Task Card：

```powershell
vega resume --repo . --task .vega/tasks/<task-card>.md
```

若目标项目把 `.vega/` 整体写入 `.gitignore`，只对生成的 Task Card 显式使用
`git add -f -- .vega/tasks/<task-card>.md`；WIP 仍按正常规则逐项暂存。

新生成的 Task Card 使用 Git 条目身份（mode + Blob）绑定交接内容。换机后的 CRLF/LF
checkout 差异不会被误判为代码变化；路径、mode、Blob 内容或 Task Card 语义发生变化时仍会
拒绝恢复。

恢复会创建新的本机 run。旧聊天、Thread ID、Trace 和凭据不参与恢复。

## 14. 完成

正常 `change` 会自动推进 `finalizing`。如果在发布父终态前中断，重新执行：

```powershell
vega change --run <run_id>
```

完成后，先回到启动任务的目录运行 `vega status --run <run_id>`。状态页会给出代码目录、
任务分支、累计 Diff 基线、Candidate 和报告位置。修改保存在受管 Worktree，不在原先保持不动的源目录。

把状态页中的实际值填入变量，再查看累计改动；只看最后一条 Candidate 提交可能漏掉前面的 Work Item：

```powershell
$worktreePath = "<worktree-path>"
$baseRevision = "<base-revision>"
$candidateSha = "<candidate-sha>"
git -C $worktreePath diff --stat $baseRevision $candidateSha
git -C $worktreePath diff $baseRevision $candidateSha -- "<repo-relative-file>"
```

报告位于启动任务目录下的 `runs/`。日常入口使用目标仓库；高级 `start --repo <target-repo>`
可以使用独立的 Vega workspace，以启动时的目录为准：

```text
runs/<run_id>/agent-final-report.md
runs/<run_id>/agent-final-report.json
```

人工重点检查：

- 完整 changed files；
- Reviewer finding 和建议优先文件；
- 实际运行的验证命令与 exit code；
- 高风险命中；
- 最终集成 Reviewer；
- 未证明事项。

Vega 到这里结束。Git push、PR、merge 和 release 由人执行。

检查累计 Diff 后，可以人工使用任务分支交付，或在干净的目标分支采纳完整改动。
先排除任务准备文件和无关历史提交，不要机械 cherry-pick 最后一条 Candidate：多 Work Item
的修改可能分布于多个提交。源基线已变化或存在冲突时，由人决定如何整合并复验，Vega 不自动采纳。
