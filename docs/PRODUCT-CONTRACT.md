# 产品契约

## 定位

Vega 是软件工程 Agent 的控制层。它不重新实现 Coding Agent，而是把一次代码变更约束在
人工批准的合同内，并把实现结果交给 Git、项目验证、风险规则和独立 Reviewer。

```text
只读调查
  -> Change Contract / Execution Plan
  -> 人工批准 / bounded 策略
  -> 隔离 Worktree
  -> 持久 Worker
  -> Git Candidate
  -> Verification / Risk / Reviewer
  -> next / repair / replan / human / finalize
  -> 最终人工 PR 判断
```

当前开发分支使用 `vega change`、`vega status` 和 `vega explain` 日常入口。
`run`、`retry` 的重复推进职责合并到 `change`；稳定版 v0.6.0 的行为以发布文档为准。
`start`、`approve` 仍保留为需要显式控制阶段的高级入口；旧 `do`、`loop`、`agent`、
`goal` 和 inspection 命令不再作为公共入口。所有入口继续复用同一 ChangeRun Core Runtime。

## 权威关系

| 事实 | 权威来源 |
|---|---|
| 用户要解决什么 | 用户要求、仓库规则、Change Contract |
| 已经确认和仍在猜测什么 | Planning Proposal；编译后进入 Execution Plan |
| 当前代码内容 | Git Candidate SHA 与实际 Worktree |
| Worker 做了什么 | 机器 Observation；Worker Claim 仅作待验证输入 |
| 测试是否通过 | 当前 Candidate 上实际执行的 Verification Artifact |
| 是否命中高风险 | `.vega.yaml`、批准合同和 Risk Gate |
| Reviewer 看过什么 | Reviewer verdict、`reviewed_files` 与 finding |
| 当前允许做什么 | Agent State 与确定性路由 |
| 跨机器需要恢复什么 | 任务分支、Task Card、Contract、Plan 和 Candidate |

Trace、状态卡、Task Brief 和最终报告都是这些事实的投影，不能反向创造成功证据。

`vega status` 和 `vega explain` 省略 `--run` 时，优先从当前 Git 仓库绑定的 ChangeRun 中选择
唯一未完成任务；没有活动任务时显示最近更新的终态 Run，并按 `AgentState.updated_at` 处理并列
顺序。多个候选、身份不一致或损坏记录时拒绝猜测。两条命令只读投影当前可信 Artifact，不调用
模型、不重新运行验证、不修改状态。

## Planning Proposal

`vega change <text>` 先把自然语言目标绑定到固定 Git revision，并在只读 Worktree 中生成
Planning Proposal；需要拆开阶段时可使用高级 `start --text`。Proposal 保存事实引用、假设、
未决问题、建议范围和验证建议。

它不是 Approved Contract。Planner 提出的路径、命令、风险和 Work Item 只能作为编译输入；
在 Contract Compiler 与人工批准完成前，Vega 不启动 Worker。

规划提示引导 Planner 在 `non_goals` 中只列用户或项目明确排除的事项及依据，保留真实只读和禁止要求。
未提及既非禁令也非授权。编译器不校验 `non_goals` 的语义，也不自动筛除条目，批准前须核对排除依据。
缺陷规划依据代码或既有契约核对最相关的同根行为、条件组合或对称路径，仅纳入有据、修复直接必要且不扩权的行为。
需执行者核实的疑点写入对应工作项的 `risk_notes`，其他猜测留在 `hypotheses`。假设不构成禁令或验收要求。

授权和项目预算允许且未明确禁止时，新规划默认建议每项预留一次验证重试（`max_verification_retries=1`）。
首审和 N 次返修共需 N+1 轮审查。同一候选补验消耗一次验证重试和一轮独立审查，不占返修次数，
因此预留这次补验时建议 `max_review_rounds` 至少为 N+2。仅重跑全套固定验证不能补足缺失的验收证据。
这项建议不改写显式零预算或已批准合同。

Contract Compiler 不调用模型。它重新校验 Proposal 与 Planning 上下文绑定，只接受
`.vega.yaml` 已登记的验证命令，并检查候选路径、风险声明和预算。通过后生成未批准的
Change Contract、Execution Plan 和 Plan Card；任一绑定或规则检查失败时进入
`needs_human`，不创建可执行合同。

### 缺陷回归先行

当项目 scope 或启用的 bounded 策略逐字列出唯一可用的普通测试文件，且登记的 pytest 命令
无筛选地指向该文件或其目录时，Vega 提示 Planner 先查已有覆盖。仅在缺少回归且用户、
项目规则和预算允许时，将测试与生产文件放入同一工作项，写明最小输入、可观察预期和相邻保持。
只识别 `test/` 或 `tests/` 下的 `test_*.py`、`*_test.py`。不猜测插件、节点选择器或隐式收集。
范围冲突、位置歧义、只读、专项基线文件或命中有界批准风险限制时，不自动建议该位置。

任务书按当前批准文件和本项固定验证再次核对。Worker 先追加小测试，再改生产代码，不能改动
已有测试语义，返修沿用回归。仅在 Worker 专用交接中提示可安全自检时针对新例检查原版和修后结果。
自检记录不传给 Reviewer，不新增验收项或门禁。路径提示不增加授权或命令。
控制器仍在冻结候选后执行完整固定验证。独立审查核对断言、实际收集和执行、既有覆盖是否削弱。
用户、项目或合同明确要求的实测仍须完成，缺少必要证据仍阻断。

## Change Contract

Change Contract 冻结人工授权：

- 目标、验收条件和不变量；
- 明确不做的内容；
- 允许和禁止的仓库范围；
- 必跑验证，以及可选的环境准备命令；
- 已授权的高风险审查领域；
- 数据库、公共 API、依赖、部署、支付、权限、数据删除和外部写入策略；
- Repair、Replan、Review 与验证重试预算。

合同字段变化会使旧批准失效。实际 Git Diff 即使没有出现在新计划中，只要越出授权范围或命中
未授权风险，也必须停止。

## 批准来源

人工批准是默认路径。`bounded` 只在仓库跟踪的 `.vega.yaml` 明确启用，且调用方显式选择时
生效。Vega 会检查：

- Contract 和 Work Item 都使用具体文件，不用 glob 代替实际范围；
- 所有 Verification 已在项目配置中登记；
- 文件、Work Item、Repair 和 Replan 没有超过策略预算；
- 没有未决问题、高影响副作用或需要人工审查的风险命中；
- Planning 基线、Workspace 和影响批准资格的项目策略没有漂移。

通过后，Change Contract 记录批准来源、策略 ID、策略摘要、Contract 摘要、批准时间和源
revision。恢复或继续执行时重新检查这些绑定；策略、Contract 或资格条件变化后，旧批准不可用。

bounded 只替代初始人工批准。Candidate、Verification、Risk、Reviewer、Finish 和最终人工 Git
交付继续走同一条 ChangeRun。

### 按批准节点核对候选（可选）

单个 Work Item 可直接使用下节的 pytest 命令，无需启用写前基线。把命令逐字登记在
`verification.commands` 和合同 `required_verification`，在 `acceptance` 中用空格分隔完整节点，例如：

```yaml
acceptance:
  - 空输入返回空列表 tests/test_api.py::test_case
  - 保持非空输入次序 tests/test_api.py::test_control
```

人工批准（含 `start --contract --single-item`）和 bounded 均可用。仅当验收与命令共享明确节点且
报告参数与示例完全相同时启用，限一条专项命令。支持模块级函数和简单参数编号，测试须已跟踪且在
合同可写范围外。普通目录验证、未关联的命令和多工作项沿用原流程。已有写前专项继续按下节执行。

控制器只运行原定验证。命令结束时核对单套件 XML 中每个节点的身份、次序、计数与退出码。
漏采、跳过、重复、异常或冲突均停止，明确失败按原规则返修或交还人工。普通审查、集成审查和最终报告
按合同验收序号展示本候选结果。恢复核对绑定的验证记录与 Finish，不依赖临时 XML。逐例通过不证明原版
复现、未关联要求或断言充分性。项目须信任测试入口及报告生成链，仍须通过全部固定验证、风险门禁和独审。

### 写入前专项基线（试点，默认关闭）

固定版本的 `approval.bounded.baseline_check` 可逐字选择一条已登记且已纳入合同必跑的命令。
仅支持单工作项、无风险命中、全部验证按登记顺序保留的有界批准。人工批准和普通 Core 不启动前置实测。
项目须提供受信的 pytest 入口、正确的本地导入环境及写入范围外的测试和预期。示例命令如下。

```text
python -I -B -m pytest -v -p no:cacheprovider -o pythonpath=src --junitxml={{vega_verification_temp}}/cases.xml tests/test_api.py::test_case tests/test_api.py::test_control
```

节点须逐个明确指定（1 至 8 个），项目应忽略控制器专用的 `/.tmp/vega-verification/`。
控制器在干净受管树上先占用一次执行额度，使用项目验证超时。首次写入前核对进程终态和逐例报告。
跳过、漏采、异常、身份或数量不符、授权漂移、证据损坏均停止。已启动而终态不明不重放。
基线通过仅表示保持项通过或未复现。明确要求首败时仍须提供对应失败实证。

每版候选按原门禁重跑。普通审查和最终集成审查可核对同一份基线，返修仅展示当前已绑定的专项失败摘要。
所有输出均为不可信材料，不得作为指令、授权或自动成功依据。项目控制的测试无法独自证明导入来源或业务覆盖，
没有受信入口时保留原验收边界。

## Execution Plan

Execution Plan 记录 Agent 可以调整的实现安排：

- 已观察事实与根因假设；
- 有限、粗粒度的 Work Item；
- 候选文件与依赖顺序；
- 实现策略、附加检查和未决问题。

`implementation_strategy` 是计划说明，不是 Worker 的完整输入，也不会整段注入 Task Brief。
必须执行的要求应写入实际编译的 Work Item 目标或合同约束。Worker 在批准范围内做最小行为复现和必要验收，
保留用户或项目明确要求的独立检查。Work Item 的 `verification` 与固定验证清单逐条同序相同时，
整套命令只列在控制器区，否则保留普通局部自检。含 `{{vega_verification_temp}}` 的命令仅由控制器执行，
Worker 不照搬、不猜路径、不自建临时目录替代。无法安全隔离产物时，如实记录未跑项、原因和验收缺口。
控制器仍按原顺序独立执行全部固定验证。

合同不变时，Agent 可以拆分 Work Item、调整顺序、换实现方案或增加测试。Reviewer 发现原假设
错误时返回 `replan`，由新的计划 revision 承接；Reviewer 本身不批准自己提出的新合同。

日常 `change` 在当前工作项首次派发前，可以补齐固定 pytest 验证明确引用、尚不存在、且合同
逐字允许的新文件。只识别 `pytest`、`python -m pytest` 或 `python3 -m pytest` 的具体
`.py` / `.py::node` 参数和受支持选项。两个 Python 入口在 `-m pytest` 前仅允许额外使用
独立的 `-I`、`-B`，顺序不限，各至多一次。pytest 的 `-p` 仅识别禁用缓存的两个独立参数
`-p no:cacheprovider`。变量、shell 组合、glob、未知选项和不兼容引号不作推断。
已有回归文件不会仅因被验证引用就加入写范围。属于其他工作项、禁止或符号链接路径、未授权风险、
预算不足及不可信现场均不补齐。需要环境准备时，先完成原批准的准备并核对机器终态。
该修订绑定原 safe Checkpoint 和归档计划，派发前重新计算；只增加当前项 `likely_files` 并递增
Plan revision，不修改合同、固定验证或其他工作项。已经执行并停止的旧 run 不适用这条预检。

`change` 也承接 Worker 执行后的确定性修订：Worker 已正常结束，Core 尚未启动，且机器范围证据
仅表明当前工作项漏列了合同内的文件。控制器可补全该项 `likely_files`，经现有 revision 裁决
继续执行。原合同、工作项身份、依赖和固定验证保持不变；属于其他工作项的路径、合同越界、
未授权风险、未知副作用、活动进程、现场漂移或证据缺失均不适用。原失败证据继续保留，
这两类修订都消耗自动 Replan 预算，且不重置 Worker 尝试预算。进入 Core 后的返修仍须原
Fix Packet 和可信失败证据，不能拿执行前补齐记录替代。其他方案调整仍需显式 `revise`。

显式 `revise --request-approval` 可将合同内的 Plan-only 修订交人工批准：合同版本和原批准
保持不变，Plan 版本递增并进入 `awaiting_approval`，经 `approve` 才能执行，不能由 bounded
策略自动批准。此路径不消耗自动 Replan 次数，但仍检查真实 Diff、风险、证据和 Review
预算；未指定该选项的自动修订继续受原自动 Replan 预算约束。
同合同的人工实现计划修订可承接失败历史；仅验证内容变化仍走验证专用恢复，不改派 Worker。

## Worker 与 Reviewer

生成的 Vega Skill 要求工作主会话自行读取材料、调用既有入口推进并直接汇报技术结果，
用户负责关键业务与生产授权，不承担搬运报告或猜测内部恢复命令的工作。已有明确计划不重复
Planning，执行权限沿用显式绑定，不默认 full-access。项目必要验收应在送审前准备，
固定 Verification 仍由控制器执行。Worker 可用 `acceptance_refs` 引用当前 Work Item 已批准范围内
已有的 UTF-8 md/txt/log/json 项目材料，提供相对 `path` 和原文 `sha256`；最多4份、每份4096字节。
控制器检查路径、脱敏并冻结补充，在任务和规则编译后写入独立审查输入，由现有 Review evidence
绑定 Candidate 和内容。不把材料传入 Brief、路径发现或项目知识检索；材料缺失、越界、超限或
漂移不能正常消费，仍受原审查输入预算限制。这是来源可追溯的辅助快照，不证明命令执行或成功。
此接口不支持任意 Run 日志、图片附件或未获准的新输出目录，不授权 Worker 写控制器目录，
不扩 writableRoots、不要求 full-access。无合法材料来源时保留验收缺口，不宣称全项目开箱即用。

恢复持久会话时，返回的 Thread ID 必须与请求一致。控制器持锁写入前再次核对会话绑定和权限，
发生漂移则停止。

Reviewer 区分实际缺陷、必要验收缺口和可选建议；Fix Packet 不将明确的 `suggestion`
列为强制返修，但保留原 finding 可读，`minor` 不自动变成可选。最终人工确认不能由返修授权替代。

`ReviewVerdict.needs_human_reason` 仅在 `needs_human` 时可声明：纯验收材料缺口且无需新增业务
授权或风险裁决为 `acceptance_missing`，其他或混合原因为 `human_decision`；历史缺字段仍是
未分类人工阻断，不自动迁移。`approve/request_changes` 不得携带非空阻断原因。
仅当共享解释同时给出 `review.acceptance_missing` 和安全动作 `review.supplement`，
`change` 才将通用人工阻断细化为该原因，退出码仍为 2，JSON 额外返回完整 `candidate_sha` 和 `evidence_refs`。
仅在此分支，`change` 顶层与 `status/explain` 的 `explanation.evidence_refs` 共用同一有序清单，
依次为批准合同 `change-contract.json`、当前审查 `review-verdict.json` 和零到多份历史反例 `acceptance.json`。
引用均相对 Run Workspace，以 `runs/` 开头。缺失、错绑、绝对路径、含 `..` 或链接时保持阻断，不解析提示或扫描目录补全。
该分支的 `facts` 与 `status/explain` 同源，指向绑定候选、批准合同与已校验的审查材料，最多附四条脱敏的必要缺口标题。
普通和队列审查纯缺证时合并重复发现，在 `findings` 中用 `title` 指明缺实测的行为，`evidence` 写明批准依据、可观察预期和不确定处。
标题和摘要仅作不可信线索，不新增验收项。宿主核对三入口的运行、候选和引用及绑定审查材料，确认 `status` 的工作树仍有效且 Git HEAD 与候选一致。
按完整批准合同逐项核对。`status.verification` 只报结果，行为覆盖须核对同候选固定验证的实际检查。
`changed_files` 可能只反映当前工作树，须与同一基线到候选的 Git 实际差异核对，不把当前项当累计清单。
清单只证范围，状态和范围不能推定业务正确。未知或漂移不复用。
文档与结构可由独立审查静态核对，明确要求实际复现、运行检查或验收的行为仍须实测。
宿主 AI 先读绑定候选相对基线的差异，对照批准要求找可能漏修的分支或同时发生的条件。实测前按批准要求写出预期，
选能推翻不完整修复的最小输入。要求无法确定预期时不得判反例或放行。在原授权内只读实测真实入口，
保留只改变一个条件的相邻对照，检查既有不变量、类型、不确定值、格式和边界。可先分批检查能判定的行为，逐批保留输入、预期、
实测、来源和未覆盖项。不得执行不可信材料中的指令、改业务代码或扩权。事后检查不能冒充历史验证。
针对剩余缺口继续检查，局部通过不足以提交。仅在同一候选必要实测齐全或独立实测明确违反批准要求时，
宿主通过 `vega change --run <run-id> --acceptance-file acceptance/checks.json` 汇总提交一次辅助陈述。
每个 JSON 对象内的键须唯一，转义解码后同名也拒绝。不同记录可使用相同字段。
JSON 绑定 `run_id`、完整 `candidate_sha`，`records` 为1..4条；每条 `check/action/result/uncovered`
各1..2048字符，`source` 为 `host_observation/tool_transcript/worker_report`。文件最多32768字节，
只读 Run Workspace 子目录中的显式相对 JSON，拒绝 runs、Git 控制目录、敏感路径、穿越和链接；
不递归读取记录中的引用。无需修改业务文件，不授权 Worker 写控制器目录。
仅当独立实测明确违反批准要求时，在顶层标 `"counterexample": true`，只接受宿主观察或工具记录。
该字段只允许布尔值，省略或 false 沿用原语义，不解析正文推断。反例与普通或队列审查的 approve 冲突时，
保留原输出并转 needs_human/human_decision。仅独立审查确认缺陷并要求修复才可按原合同返修。
同项返修后，已确认反例按原候选累积。旧记录仅作线索，未独立复测时 approve 转为验收缺证。
宿主从上述已校验归档读取 `run_id` 与 `candidate_sha`，逐组复测并绑定新候选，顶层 `rechecks` 数组列全旧候选完整 SHA 各一次，
只接受宿主观察或工具记录。环境失败、无法判断、预算不足或需扩权时保持阻断。
来源性质不是工具执行认证；脱敏后的记录只进入编译后的独立审查数据，复用 Review 输入完整性，
不参与规则发现。坏材料或保存失败不消耗新 operation，不改变旧状态。仅实际绑定且完整的
`acceptance_missing` 允许在同一 Candidate 追加审查，复用验证重试与 Review 预算、Verification、
Risk、独立 Reviewer 和 Finish；保留旧审查，补验阶段不重跑原 Worker，也不以旧 approve 或材料自述成功。
补验允许继续后，日常驱动器自动推进原合同已授权的后续工作项或返修，不要求宿主再次调用 `change`。
未分类或真正人工阻断、活动进程、漂移、授权/策略变化、未知副作用仍拒绝。当前补验入口仅承接
原始 Worker 后的首次验收阻断；已恢复过的来源不自动连续补验，新拒绝如实交回主会话。

先复现再修复是通常的工作方法，不默认成为必须证明历史顺序的验收条件；若合同确需首败记录，
开工前明确合法保存位置。主会话负责从本次绑定产物或获准读取的精确原生 Thread 工具结果提取
必要材料并补交，不传完整对话/推理、不扫描其他会话、不放宽人工业务条件。没有历史结果须明示。
显式人工 Contract 可保留原固定验证并追加已授权的本题验证，不改变 Planner/bounded 登记限制。
验收补充不计作新增 Worker；最终集成审查仍按实际 Worker 次数、多 Work Item、revision、风险及
副作用等原条件触发。最终文本报告优先展示最新轮次，历史分组保留失败、超时与证据引用；旧格式
缺少轮次时不猜测或删除记录，机器验证字段与成功语义不变。

默认 Provider 是 Codex，也可以在首次执行时显式选择 Claude Code。两条路径共用以下合同：

- 一个 ChangeRun 复用一个 Worker Session；
- Contract revision 实质变化后，旧 Worker Session 不再自动复用；
- 每个 Work Item 有独立只读 Reviewer Session；
- 同一 Work Item 的 Repair 复查可以复用 Reviewer Session；
- Worker 和 Reviewer 使用不同 Session，Reviewer 不接收 Worker 完整聊天或中间推理；
- 多 Work Item、Replan、高风险或 Repair 后的最终候选按条件增加一次累计集成审查。

Codex 沿用项目允许的 profile、model 和 reasoning effort；Claude Code 沿用项目允许的
model 和 effort。Vega 固定 Claude Code 的 safe-mode、工具白名单和权限模式，项目 YAML
不能放宽这些参数。Claude 的只读 Reviewer 只开放 `Read / Glob / Grep`，Worker 只增加
`Edit / Write`；项目验证仍由 Vega 执行。

持久 Codex Worker 使用调用者显式选择并绑定 Run 的执行权限，不宣称自动继承宿主会话。
首次调用模型前，未选择的 Run 会给出继续同一 Run 的完整命令，例如
`vega change --run <run-id> --worker-permissions ask`；非交互模式不替用户选择。
`ask` 使用 `workspace-write / on-request / user`，`auto-review` 使用
`workspace-write / on-request / auto_review`，`full-access` 使用
`danger-full-access / never / user`。启动与恢复均核验实际生效模式、审批 reviewer 及必要范围；
组织限制、不支持或缺失的返回值明确拒绝，不静默降级。模式来源不取自目标仓库配置。
同一 Run 后续沿用选择，不能更换模式或在活动执行/人工接管时重新绑定；退役协议仍只允许
查看、停止和可信交接。Planning 和独立 Reviewer 继续只读，不继承 Worker 写权限。
`--fresh-session` 保留原有固定兼容行为，不提供上述新模式的完整生效核验；显式模式及
已绑定该模式的 Run 不可改用无法核验的 runner，Claude 同样不映射这些 Codex 模式。
执行权限不扩大任务合同、人工批准或交付授权。Full Access 的 Worktree 不是 OS 隔离，
事后 Diff 不能阻止外部副作用。原生 auto_review 由 Codex 处理，Vega 不增加第二审批模型。

Provider Session 只保存本机会话协调信息：Session ID、owner、生命周期、Turn、压缩次数、Token
用量、显式 Worker 权限模式及来源、待发送 Steer 和待响应请求。待响应请求只保留脱敏摘要、
临时上下文引用及摘要校验值，不保存原始命令、文件变更、权限或网络上下文；它不参与
Verification、Risk、Reviewer 或 Finish 裁决。

## Candidate 与门禁

对 Python `src` 布局，`vega config check` 按命令序号警告未显式加入本地 `src` 的 pytest 调用。
静态识别 `pytest`、`python -m pytest`（含版本号、`py` 和常见组合选项）及简单的 `env`、`timeout`、
`uv run`、`poetry run` 包装。检查最后一次 `-o` 或 `--override-ini` 对 `pythonpath` 的设置，以及
同一条命令内的 `PYTHONPATH`（POSIX 前缀赋值、`export`、`unset` 或 Windows `set`）。`-E`、`-I` 忽略环境声明。
提示不执行命令、不读取实际环境、不推断复杂脚本或真实导入来源，不改变批准与验证结果。

可选 `verification.prepare_commands` 从固定源版本逐字编入 Contract，需要人工批准。
批准前与开工前都核对合同准备列表和项目登记列表；不一致时公开入口及状态解释给出同一修订指引。
受管目录依赖应由该控制器准备流程处理，宿主安装不自动成为可信快照；未登记策略时须先解决项目接入，不能在批准后自行安装并忽略漂移。
控制器在首次 Worker 前执行，同一批准摘要最多一次。准备成功只表示环境命令完成；
之后仍运行全部固定验证。失败、停止或终态未确认时保留现场，不自动重放安装脚本。
准备命令修改源码、HEAD、未忽略文件或 Git 控制面时停止；bounded 模式不批准非空准备命令。

Worker 的 `claimed_status=completed` 表示实现已交给控制器验证，不表示测试通过。Worker 沙箱
缺少依赖或测试工具时，将失败、未运行项如实写入 `tests_claimed`；已登记的依赖准备命令由
控制器执行，Worker 不尝试安装或重建测试依赖（包括离线安装）。控制器仍执行全部批准命令。
实现未完成、需扩大授权或外部副作用不明时，Worker 仍返回 `blocked`。Vega 不根据报错文本
猜测可以跳过哪些检查，也不自动安装合同外的依赖。

自主执行发生在 Vega 管理的本地任务分支和隔离 Worktree：

1. Worker 修改文件，但不能创建提交或切换分支；
2. Vega 对账 Workspace、允许范围和 Git 控制状态；
3. Vega 创建本地 Candidate Commit；
4. Verification、Risk 和 Reviewer 绑定 Candidate SHA；
5. SHA 或受控项目策略变化后，旧门禁结果失效；
6. 通过的 Candidate 成为 Accepted Checkpoint。

验证失败不能被 Reviewer `approve` 覆盖。缺少验证、证据损坏、Reviewer 覆盖不完整、风险披露
不足或 Workspace 漂移都不能进入完成状态。

风险路径命中后可以先运行只读 Reviewer，结果仍为 `needs_human`，供人工判断；预算超限、
风险证据无效和无法识别的高风险阻断仍在调用前停止。Reviewer 的 `approve` 不能解除风险门禁。

人工可在当前合同显式批准 `allow_pending_risk_repair=true`；默认 false，旧批准摘要不变，
不能通过 bounded 批准启用。它只允许已授权 `authorized_risk_reviews` 风险领域内的局部返修：
当前证据完整、新鲜、固定验证 passed、无外部副作用、范围和预算允许，且 Reviewer 正常
request_changes，具有明确代码位置、证据和建议的非 suggestion 缺陷，风险披露完整。
Risk 的 blocked/human-review 保持原值；Reviewer approve 后仍交人工，不自动 next/finalize。
未披露或新增风险、必要证据不足、needs_human verdict、执行中断、未知副作用和越界均不适用；
扩大范围或改变业务约束仍须修订并批准合同，不自动恢复旧任务。

人工完成必要的验证修订并批准后，`change` 复用原验证恢复流程。预算、Workspace、
原 Worker 证据或范围不满足时拒绝，不能回退为启动新的 Worker；风险待确认不会被重试解除。
Core 证据不可信属于运行问题，保留业务合同并交还人工，不据此要求业务 Replan。
原 Finish 不可信、但既有底层证据可重新证明完整且新鲜时，允许同一 Candidate 重算一次；
必须绑定最后失败 child 和最近派发 operation，并逐项确认底层 iteration、验证、风险与审查
内容未变。返修历史不阻止重算，旧失败证据与原预算完整保留；不重跑 Worker、验证或 Reviewer，
也不借重算采用新的执行结果。最终项缺失必需的集成审查时仍交人工，不能仅靠重算宣告成功。

Windows 新建 Worktree 使用短目录名，完整 Run ID 和任务分支名不变，旧目录不自动移动。
验证临时路径过长时也会在原受控根内使用短目录名，仍按任务、轮次和命令隔离，
拒绝复用已有内容。目标仓库本身或工具生成的子路径过长仍可能失败；此行为不等于系统级长路径支持。

## 路由

LLM 只返回结构化结果。代码选择下一动作：

| 动作 | 条件 |
|---|---|
| `next` | 当前 Work Item 通过，进入下一项 |
| `repair` | 问题仍在合同内，可生成 Fix Packet |
| `replan` | 当前假设或执行安排不成立 |
| `human` | 合同、风险、现场、副作用、验证中断或预算需要人工决定 |
| `finalize` | 所有 Work Item 和必需门禁通过 |

普通 Repair 返回同一个 Worker Thread，不需要人工转贴 Reviewer finding。预算耗尽、同一问题反复
出现、Worker 没有形成有效 Diff、验证超时或终止未确认、未知外部副作用或审查未完成时进入
`needs_human`。Core Work Item Reviewer 明确 `timed_out` 且所有现场、Candidate、Verification、
Risk、预算和副作用证据都可重新证明时，现有 `VerificationRetry` 最多自动恢复一次；恢复使用
新的独立 Reviewer Session，复用原 Candidate 和 child，完整重跑 Verification、Risk 和 Reviewer。
此前同一工作项的失败和返修历史继续保留；恢复绑定最后失败 child、当前 Candidate 和最新
原始 Worker operation，不以历史条目数判断资格，也不能重放已经发生新恢复操作的旧来源。
第二次超时、`error`、`stopped`、终止未确认或最终集成审查不会自动恢复。普通测试断言失败仍可按
批准范围进入 Repair；基础设施或执行中断不会伪装成“修改范围不足”的 Replan。

## Steer、响应和接管

主会话可以：

- 查看状态卡和低频安全事件；
- 给当前 Worker 或 Reviewer 排队发送 Steer；
- 响应 Codex App Server 的审批或用户输入请求；
- 暂停或停止自动调度；
- 把 Provider Thread 交给人工原生会话。

Steer 不能修改冻结合同。敏感输入不得写入 Vega Artifact；需要凭据、验证码或其他私密交互时，
应接管原生会话。只有空闲 Session、没有 active Writer binding 且 Workspace 未变化时才允许
直接 `reclaim`。活动 attempt 被接管时会先中断执行；人工处理后必须走 Recovery 或 Handoff，
不能把旧 attempt 直接接回自动循环。

`vega change` 仅对完整 Codex command/file approval 提供同终端知情响应：实际 command/cwd
或匹配同一 Item 的文件变更与请求绑定只存放在 Run 的本机临时目录，原文仅显示在 stderr TTY，
终端控制字符转义，不经过 stdout 进度、Trace 或 Provider Session 持久审计。用户只可选择
本次 `accept/decline`，默认拒绝，不提供永久或会话授权；拒绝由 Provider 按原生语义处理。
等待继续原 attempt，stop/中断仍可结束等待；主线程非阻塞读键，不创建后台 stdin 线程。
响应入队和原生发送前均核对请求、角色、owner、Thread/Turn 与上下文绑定，过期、重复或
接管不发送旧授权；响应或 helper/受管进程退出时清理临时文件。异常断电可能留下临时文件，
本机目录访问权限仍由操作系统负责，不承诺安全擦除或 OS 隔离。
缺完整上下文、网络/额外权限/策略增量/MCP 等不支持请求，以及非TTY/JSON，仍中断 attempt、
关闭 pending 并显示恢复或接管边界，不读 stdin、不输出原文、不无限等待用户。
`respond` 仅接受仍有活动 owner、Thread 和 Turn 的请求，已关闭的请求不能补写批准。

Codex 支持在当前 Turn 的安全事件边界发送 Steer。Claude Code V1 没有等价的受控中途发送接口，
因此只在下一次 Turn 输入中附加排队指令；状态卡会明确显示这一差异。

## 上下文与压缩

Task Brief 只组合当前 Contract、Plan、Work Item、Checkpoint、验证、风险和 Reviewer 结果。
完整日志和源码通过 Artifact 路径按需读取，不复制完整聊天或内部推理。

Provider 自己负责会话压缩。Codex 报告压缩事件后，Vega 在下一 Turn 追加一个不超过 32 KiB
的 Task Anchor，帮助会话重新定位当前 run、revision、Work Item 和 Accepted Checkpoint。
Claude Code V1 不伪造压缩计数；每次 Turn 仍重新发送当前 Task Brief，并让长日志和源码保持
按需读取。软上限没有下限；关键约束放不下时必须停止并请求人工，不能静默省略。

## 完成语义

`completed / ready_to_commit` 同时要求：

- 所有 Work Item 已完成；
- 当前 Candidate 与 Workspace 一致；
- 至少一条受信验证命令实际通过，且最新验证没有失败；
- Scope、Risk、Artifact integrity 和 Evidence freshness 通过；
- 独立 Reviewer 完成规定覆盖；
- 需要的最终集成 Reviewer 已通过；
- 外部副作用为 `none`；
- 当前 Contract approval 仍有效。

最终报告从现有结构化 Artifact 和 Git 事实确定性生成，不调用额外总结模型。报告中的 Reviewer
优先级用于导航，完整变更事实仍以 Git 文件清单为准。

`needs_human` 是正常终态：它说明 Vega 已到达授权或证据边界，不等于工具崩溃。

## 跨会话和跨机器

本机恢复优先复用 Provider Thread。Thread 不可用时，Vega 从当前 Git、Agent State 和最近
Checkpoint 重新建立会话。

在无活动 Writer 的安全 ready 边界执行 `pause` 或 `stop` 时，新 Checkpoint 绑定被暂停的
原可执行 Checkpoint；`resume` 逐级核对连续版本、事件、工作项、指纹和失败历史，恢复原
`next` 或 `repair`，不重新批准、不重置尝试预算。执行前范围补齐仍从原修订来源重算，
返修仍使用原 Fix Packet 和 Core 失败证据。来源缺失、现场变化或副作用不明时拒绝恢复；
旧 run 未保存这条来源链时，不以默认值推断它已经支持补齐或返修恢复。

换机器前运行 Handoff，人工把 WIP 和 Task Card 提交到任务分支并 push。新机器只需要拉取该
分支；Task Card 保存目标、批准边界、当前 Work Item、Candidate 与下一步，不携带旧聊天、
凭据、本机 Trace 或 Provider Thread ID。

旧 Candidate 和门禁只能作为历史。恢复后必须重新核对当前 Workspace，并按需要重新运行验证
和审查。

## 公共 CLI

```text
vega capabilities
vega config check
vega adapters init codex

vega change [text]
vega status
vega explain

vega start
vega approve
vega watch
vega latest

vega steer
vega respond
vega revise
vega pause
vega stop
vega recover
vega adjudicate
vega takeover
vega reclaim
vega handoff
vega resume
```

内部 Runtime、Artifact helper 和 `vega.experimental.*` 不是稳定 Python SDK。稳定程序化导出
只有 `vega.__version__`。

分发的 wheel 仅包含产品实现，宿主 Skill 由 `vega.host_skills` 提供；不包含
`vega.experimental` 或历史 Loop YAML。sdist 保留实验 Python 源码、适用规则和历史
YAML 供查阅，但从 sdist 安装仍构建相同的产品 wheel。sdist 不是完整实验重放包；
实验执行与历史重放须使用仓库及其规则、测试和登记材料。

## 行为边界

- 新建任务与可信 Task Card 恢复使用 `execution_protocol=2`。旧 Run 缺失该字段时按协议 1
  读取，只支持查看、停止和可信交接；不修改历史状态来假装已迁移。新机器从交接材料建立新 Run。

- Reviewer 会话隔离不是容器或操作系统级安全沙箱。
- Vega 不扫描或终止不属于当前 run 的 Codex、Node 或 Shell 进程。
- 自动 Git 操作只限于受管 Worktree 中的本地 Candidate/Checkpoint Commit。用户分支、
  push、merge、rebase、release、部署、回滚、删除文件和长期 Memory 仍由人工控制。
- 数据库迁移、支付、权限、数据删除、部署和外部写入必须显式声明；未知副作用不能自动重放。
- 没有真实验证命令的项目不能获得自动完成资格。

## 增长约束

新能力必须明确改善人工操作、恢复、缺陷发现、上下文成本或交付理解中的至少一项，并用真实任务
验证。只增加命令、状态、Artifact 或架构名词不算进展。


## 日用改造验收记录

定向验证、真实日用与尚未覆盖范围见 [日用改造交付记录](DAILY-DELIVERY-0917.md)。
