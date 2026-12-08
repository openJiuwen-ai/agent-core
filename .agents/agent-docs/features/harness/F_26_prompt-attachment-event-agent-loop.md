---
title: Prompt Attachment Agent Loop 事件接入
author: yangzequ
author_email: yangzequ1@huawei.com
author_note: 由 Git 首次新增记录 03054a1ad 补充
id: F_26_prompt-attachment-event-agent-loop
type: F
modules:
- openjiuwen/harness
files: []
designs: null
design_note: 正文引用设计依据 2026-11-03-openjiuwen-prompt-attachment-event-agent-loop-plan，本仓 designs/ 中未找到对应 D，待核实
---

# Prompt Attachment Agent Loop 事件接入

## 元信息

| 项 | 值 |
|---|---|
| 类型 | feature |
| 日期 | 2026-11-07 |
| 范围 | `PromptAttachmentManager`、`DeepAgent`、factory、`BuildContext`、`DeepAgentSpec` |
| 关联 spec | `S_06_prompts-and-l10n.md`（Harness Prompts 与 i18n 规约） |
| Core 契约 | [F_16 `prompt.attachment`](../../../../openjiuwen/core/events/docs/features/F_16_prompt-attachment-event.md) |
| 设计依据 | `2026-11-03-openjiuwen-prompt-attachment-event-agent-loop-plan` |

## 背景

Harness 的 attachment 不是直接写入模型窗口，而是先作为带 metadata 的 `UserMessage`
写入 context history。为了让扩展在这个边界观察或改写 attachment，manager 需要获得
一个显式的 live EventBus，同时不能把 bus 塞进可序列化的 `DeepAgentConfig` 或 Spec。

## 接入决策

依赖沿以下路径传递：

```text
BuildContext.extension_bus / extras
  → DeepAgentSpec.resolve_parts()
  → DeepAgentParts.extension_bus
  → apply_deep_agent_parts()
  → DeepAgent.set_extension_bus()
  → PromptAttachmentManager.event_bus
```

`BuildContext` 增加 live-only `extension_bus` 字段；为兼容已有 team runtime，读取 helper
也识别 `openjiuwen.extension_bus`、`extension_bus`、`_extension_bus` 和既有
`team.extension_bus` extras。`DeepAgentParts` 和 factory 参数只携带这个运行时句柄，
不改变 `DeepAgentConfig` / `DeepAgentSpec` 的序列化形状。

manager 在 `sync_to_context()` 内完成候选判断和事件批处理，保持原 renderer、稳定排序、
snapshot/delta hash、history metadata、ContextEngine 选窗及 provider role projection。
事件结果只影响本次待渲染的 attachment 副本：改写文本写入本次 history，状态仍按原始
attachment 内容计算；返回 `None` 只省略该片段。

## 无扩展兼容性

`DeepAgent(card)`、未带 bus 的 `create_deep_agent()`、以及没有 live BuildContext 的冷恢复
均令 `manager.event_bus is None`。此时事件阶段直接返回原候选集合，不调用 `trigger()`、
不创建事件任务，现有 attachment 结果和逻辑保持不变。

有 bus 但没有用户或内置扩展 handler 时，Core event pass-through 返回原文；这条路径只
增加事件契约的空载层，不改变原有 message 内容、顺序、状态和投影结果。

## 拒绝的方案

- 在 ReActAgent 的两个 attachment 同步调用点分别接入事件：会造成重复触发和两处逻辑漂移。
- 从 `Runner.get_extension_bus()` 隐式读取：manager 作为可复用组件无法明确区分 agent 实例，
  也会让无 bus 测试路径出现隐藏全局依赖。
- 把 event bus 放入 Pydantic config/spec：bus 含异步运行时状态，不能安全序列化或跨进程恢复。
- 用事件改写结果更新 manager 的 source hash：扩展显示变换不应伪造 attachment 源变化。

## 验证

新增测试覆盖：

- snapshot 每个候选触发一次，批内并发，全部完成前没有 history message；
- delta 只触发 changed，origin/metadata 等内部字段不制造新 hash；
- handler 改写、省略、异常回退和取消传播；
- `DeepAgent`、`BuildContext`、`DeepAgentSpec` 到 manager 的显式 bus 传递。

既有 `test_prompt_attachment_manager.py` 全部回归，确保无 bus 的旧路径继续通过。

## 已知遗留

跨进程冷恢复不能自动携带 live EventBus；宿主需要在恢复时重新构造并注入。未注入时按
设计回退为无扩展路径。


## 2026-11-30 提示词与 Todo 消费链归并记录

以下内容由 MengHan18 续写，归并原 `F_20261124_1130_prompt-source-consolidation` 的实施与验证记录，保留原决策与历史测试事实；原记录不再单独建档。该整理复用本文件的 Harness 提示词与运行时附件消费入口，减少独立文档及索引差异。

## Harness 提示词精简与待办接口统一

### 背景

减少系统规则、工具说明和动态 Agent 目录中的重复内容，并统一待办管理接口，降低模型理解和调用多套工具的负担。

### 实施与取舍

- 在原 section 和 ToolMetadataProvider 中直接维护简明英文，由共享消费者统一使用；保留用途、权限边界、上下文恢复及协作职责。
- 动态 Agent 目录按实际配置生成，保留类型用途、自定义说明和浏览器能力限制；不重复展开内置子工具清单。
- 合并四个 Todo 工具为 todo_write，配合框架提供的 todo_snapshot 读取当前状态；既有任务循环、模型选择、验证和活动展示同步迁移。
- 不维护第二套 brief 文案、文本指纹替换或冻结工具名单，避免源规则更新后出现两套描述不一致。

共享英文说明也会影响 Work 等消费者和 BM25 索引文本。保留 edit_file 空 old_string 的适用限制，以及共享 bash 的安全替代、hooks 和签名约束，避免短文案改变工具含义。

### 接口与兼容

Todo 是接口变更：旧工具类及工厂导出被移除，下游宿主需要配套迁移。完整写入、revision 冲突、持久化及快照契约见 [S_05 工具契约](../../specs/harness/S_05_tools-contract.md)。提示词装配和语言边界见 [S_06 提示词与本地化](../../specs/harness/S_06_prompts-and-l10n.md)。

其余说明精简不改变工具执行接口或权限机制。正式集成先合入 core，再更新宿主的官方依赖版本。

### 验证与边界

2026-11-28 合并上游后的候选，在 Python 3.11 下执行 todo_write、todo、TaskPlanningRail 和 prompt contracts 定向测试，72 项通过。本次文档整理未修改业务代码或测试，也未重跑这些用例。

定向测试不代表全仓、Linux 或 benchmark 已通过；共享说明的语义召回和真实任务质量仍需评估。历史抓包数字及多轮测试过程不作为当前接口契约维护。

## 2026-12-07：向 v0.1.22.agent_os 发布分支移植

本节由 MengHan18 续写。目标是把 develop 已合入的提示词精简和 todo_write 接口迁移移植到
`v0.1.22.agent_os`，不引入极简模式，也不覆盖发布分支的新功能。

- 保留发布分支已有的有界文件读取和编辑前刷新规则，只压缩说明文字。
- 保留发布分支 MoA 的 evidence/scoring 拆分；其 verifier 已不读取 Todo，不移植旧的 Todo 注入实现。
  对应回归仅把旧工具类引用换为 TodoWriteTool，保留“不读取 Todo”的断言。
- Todo 仍通过 SysOperation.fs() 访问实际工作区；首次创建和后续更新分别使用 create_if_absent
  与内容哈希条件写入，避免跨沙箱写宿主路径或覆盖并发更新。
- 不移植源提交中与本次功能无关的 Symphony 超时测试调整；原发布分支测试保持不变。

本次候选在 Windows / Python 3.13 下完成：Todo、任务循环和提示词测试 110 项通过；MoA、
子代理活动、模式 rail 和工具渲染测试 159 项通过（另有 4 个 subtests）；本地文件系统条件写入测试
4 项通过。Python 3.11 的首轮收集因现有环境缺少 opentelemetry.exporter 中止，未据此修改产品。
尚未运行全仓、Linux CI、云端模型或 benchmark，不以本地定向测试替代这些结论。

#### 2026-11-30 流水线回归修复

流水线报告一处源码行超过 120 字符，以及四个单测失败。本次恢复现有文案契约，保留其余精简内容：

- 工作空间读取适配器通过固定的中英文 `file_path` 句子，将基础卡片的绝对路径说明替换为当前权限下的路径说明。精简改写导致替换未命中，模型可见说明与实际约束矛盾。恢复基础描述中的替换锚点，不改路径校验、权限逻辑和基础卡片复制行为。
- 英文 Safety 恢复明确禁止虚构工具结果、文件内容、执行状态和已完成操作的表述。
- 网页抓取说明恢复 HTTP 状态与内容状态不同，以及验证码、认证限制和空壳页面不能作为证据的完整关键句。
- 超长字符串拆成相邻字面量，保留拼接后的空格、分段读取与定向复核规则。

Windows Python 3.11 下，修复前复现相同四项失败；修复后完整运行 `test_workspace_read_tools.py`、`test_security_rail.py`、`tools/web/test_web_retrieval_quality.py` 和 `prompts/test_prompt_contracts.py`，共 **92 项通过**，未修改或放宽既有断言。主开发环境缺少 `opentelemetry.exporter`，因此使用包含该依赖的已有验证环境，`PYTHONPATH` 指向目标分支的独立 worktree。按仓库要求未运行格式化或静态检查工具；Linux 全量结果待 PR 流水线验证。

后续调整基础读取说明时，需要同时验证工作空间适配器，避免只改文字却使路径说明转换失效。本次不重构该适配器。

#### 2026-11-30 全新会话首次 Todo 写入覆盖

在既有 `tests/unit_tests/harness/tools/test_todo_write.py` 增加 `test_todo_write_first_write_creates_missing_session_directory`，分别覆盖 workspace 已存在和不存在两种情况。工具构造后、首次 invoke 前显式确认 session 目录及 todo.json 不存在，并确认只读 load_snapshot 不创建目录；调用后检查实际落盘内容、revision 和重新读取的完整快照。

当前依赖要求 `filelock>=3.25.0,<4`，其锁实现会在创建锁文件前创建父目录。保留 TodoWriteTool 的既有锁和原子替换流程，不为该静态走读意见新增生产代码。

在 Windows Python 3.11 下，以最低支持的 FileLock 3.25.0 和验证环境的 3.29.0 分别执行完整 `test_todo_write.py`，两组均为15项通过（含上述两种首次写入场景）。本轮未执行 Linux 测试或静态检查；该提交保留此前全部生产代码，仅增加显式回归覆盖及本段验证记录。

### 2026-11-30 恢复 SysOperation Todo 存储边界

- `tools/todo.py` 通过传入的 `SysOperation.fs()` 读写实际后端；显式省略 operation 的直接构造保持本地默认。沙箱路径按 POSIX 词法拼接，不在宿主执行 resolve，不把未知/不支持的后端切换成本地存储。
- 首次发布使用 `create_if_absent`，更新使用 `expected_content_sha256`。版本检查和发布由存储后端原子执行；冲突返回最新快照，任务循环按 ID 在最新列表上合并状态并有限重试，保留并发新增条目。
- `TaskPlanningRail` 传递当前运行的 SysOperation；已注册 Todo 工具只有使用同一 FS 后端时才复用，避免沙箱会话误用本地实例。
- 本地 `core/sys_operation/local/fs_operation.py` 的条件写在现有跨进程写锁内先写临时文件，再原子发布；首次创建通过排他硬链接发布，更新通过 replace 发布。普通非条件写语义不变，失败不留下半个 Todo 文件或破坏旧版本。
- 远端必须真实支持并声明 `supports_conditional_write`，不支持时在工具构造阶段明确拒绝。不用普通写覆盖模拟 CAS，也不用宿主机文件锁代替沙箱并发保证。

沙箱回归使用真实 SysOperation 与 Sandbox FS 适配器，加上隔离的内存网关测试替身，不等同于真实容器验收；本地回归使用真实文件系统和故障注入。覆盖首次写入、更新、并发冲突、重读、权限拒绝、状态合并、任务循环同步与快照发布。

Windows Python 3.11 / FileLock 3.29.0 下，Todo、TaskPlanningRail、TodoItem、工具渲染及提示词契约5个文件共101项通过；本地FS普通/条件写3项通过。补充目标写权限检查后，Todo与条件写的32项定向测试再次通过。沙箱用例使用真实 SysOperation/SandboxFsOperation 与网关替身，覆盖注册、首次写入、更新、重读、冲突、任务循环状态同步及附件快照；未执行真实沙箱服务、Linux全量或benchmark。


### 2026-11-30 CI strict 异步 fixture 修复

CI UT 报告中 `test_todo_write.py` 有21项初始化错误，首个根因是异步 autouse 清理 fixture 使用了 `pytest.fixture`，在 strict 模式下未被 pytest-asyncio 接管；后续 runner/finalizer 断言为该初始化错误的连带表现。此前本地强制 auto 模式使该问题未暴露。

在原测试文件显式导入 pytest_asyncio，并使用 `pytest_asyncio.fixture(autouse=True)` 注册异步清理。保留全部测试断言、业务实现与存储保证，不改变仓库或 CI 的异步模式配置。

本地 Windows Python 3.11：修复前 strict 模式单例复现与 CI 相同的初始化错误；修复后保留仓库 conftest，以 strict 模式执行整个 Todo 测试文件，29项通过。该结论限定为 UT fixture 修复；当前静态检查任务日志仅给出 no pass 和结果页链接，未包含具体规则/行号，不能据此声称静态检查或全量流水线已通过。


### 2026-11-30 CI 多行生成器与取消清理测试时序修复

- `harness/tools/todo.py` 的缺失文件判断由多行 `any(...)` 生成器改为普通循环，处理 G.EXP.04；保留四种缺失文件标记、首次写入行为和其它读失败的异常语义。
- 最新 CI 报告剩余一个失败：Symphony 的 `test_interruption_waits_for_model_cleanup_before_return[deadline]` 在等待模型启动时超时，尚未执行清理断言。该测试在修复前与 upstream/develop 对应文件内容一致，不是本次提示词或 Todo 改造新增的测试。
- 原用例给整个构建 50 毫秒预算，同时要求模型一定启动。通过测试插件在 prepare 阶段增加 150 毫秒启动延迟，可复现相同的等待模型启动超时，证明原用例存在时序竞争；该复现不代表已测得 CI 的实际启动延迟。
- 在既有 `test_injected_model_build.py` 中，仅对该用例的构建时钟使用隔离替身，确认模型已进入后再让总预算到期。仍执行真实的构建超时检查、模型取消及清理流程；保留清理完成、单次调用和不发布索引的断言，增加取消/超时原因断言与失败后的任务收尾。不修改共享 time 模块、asyncio 时钟或 Symphony 业务代码，也不通过跳过测试或放宽业务超时规避问题。
- Windows Python 3.11、pytest strict 模式下，相同 150 毫秒延迟注入后两个参数用例均通过。原用例在同一注入条件下失败；插件及日志保存在仓库外 runtime 目录，不进入 PR。随后保留仓库 conftest、使用 strict 模式执行整个 Todo 与该 Symphony 测试文件，70项通过（Todo 29项、Symphony 41项）。

公开接口、配置、默认值、产物协议均无变化，无需改 Symphony README 或配置导出。此次检视的需人工确认项：无；Linux 全量 UT 与静态扫描仍以新提交的 CI 结果为准。


### 2026-11-30 团队自主认领提示词补齐 Todo 接口迁移

`agent_teams/prompts/cn/dispatch_autonomous_teammate.md` 和对应英文模板仍指导成员调用已移除的 todo_create/todo_modify。这是 Todo 接口合并后的消费者遗漏，不是本轮静态表达式或 Symphony 测试修复引入。现将两种语言统一为 todo_write：整表提交 todos、保留其它条目及原 ID、首次建表省略 revision、更新使用最新 todo_snapshot 或写入结果中的 revision；冲突时基于返回列表合并变更并使用返回版本重试。个人待办与团队看板仍分别完成，团队任务继续通过 claim_task(status=completed) 关闭，不更改团队派发、完成交接或运行时存储逻辑。

在已有工具描述测试中增加双语回归，走真实 build_team_dispatch_section → 模板加载 → section.render 入口，检查不再出现四个旧工具名，并检查整表、版本、冲突和看板完成规则。修改前两个语言用例均失败，证明回归能捕获该遗漏。规则沿用 S_05_tools-contract.md 的已有 Todo 契约，不新增 API 或改变配置，无需重定义团队派发契约。

为保持 PR 不超过50个变更文件，将本 PR 新增的 test_todo_write.py 中全部测试、辅助类和 fixture 合并到已有 test_todo.py；将新增的 test_prompt_contracts.py 中全部测试合并到已有 test_tool_descriptions.py。原测试函数体与参数化通过 AST 对照确认一致；原 level0 标记改为逐函数标注，Todo 清理 fixture 通过逐测试 usefixtures 限定作用范围，避免影响目标文件原有的 TodoItem 测试。只归并文件，不减少用例或断言。上文历史测试文件路径仍保留当时验证记录；当前验证入口以这里的新路径为准。

Windows Python 3.11、pytest strict 模式且保留仓库 conftest：完整执行 test_todo.py、test_tool_descriptions.py、test_completion_handoff_wording.py 与 test_task_planning_rail.py，共127项通过。测试包含原有 Todo 沙箱读写/状态同步及提示词契约回归。未运行真实容器或 Linux 全量，远端流水线结果需另行确认。

此项不等于全部历史 API 文档及系统测试已经迁移；其余遗留不在本轮第三条提示词修复的完成范围内。

## 2026-12-07：发布分支补入 PR 4230 沙箱写入修复

继续在 v0.1.22.agent_os 移植候选上补入已合入 develop 的 PR 4230。没有原生条件写入能力的沙箱，
现在可由宿主显式提供按 Todo 文件共享的异步锁；TaskPlanningRail 将此锁传给 TodoWriteTool。
读取、revision 校验、更新及状态同步使用同一把锁，取消调用后仍等待已发出的写入结束才释放锁。
本地或声明原生条件写入能力的后端继续使用原来的 CAS 路径。

不默认替沙箱创建进程内锁，也不回退到宿主路径；宿主需要保证所有写入方共享锁。
普通沙箱写回不具备原子替换的进程崩溃保证，边界见 S_05。没有能力声明、也没有显式宿主锁时仍拒绝注册。
发布底座没有 develop 后增的逐步检查点 Todo hooks，因此不因补丁上下文引入整套 step-resume 功能；
保留 TodoWriteTool.restore_file 的锁保护能力，供宿主调用。

测试保留 PR 4230 的并发版本冲突及取消写入生命周期回归；将既有真实 SandboxFsOperation +
模拟网关的任务规划集成用例参数化，同时覆盖原生条件写入和宿主锁路径的注册、首次写入、快照与状态同步。
本次依用户要求仍与原移植合成一个提交，文件数相对官方发布底座保持 48。PR 4203 另分一批。

本轮 Windows / Python 3.13 定向测试 77 项通过，覆盖整个 Todo、TaskPlanningRail 与 skeleton 测试文件。
未执行真实 JiuwenBox、跨宿主进程锁服务或 Linux 全量测试，不据此承诺下游已配置共享锁。

## 2026-12-07：第二批移植 PR 4203

本批基于已补入 PR 4230 的第一批候选，独立移植 PR 4203：缩短共享 section 文案、支持平铺基础
system_prompt_sections、按组写入运行时附件，并在摘要压缩后从当前生产者恢复完整目录快照。
用量预览保持只读；恢复仍失败时终止请求，不带缺失附件继续调用模型。配置、默认和恢复契约见 S_06。

发布底座的 SkillUseRail 使用同步刷新和已有 TTL，而 develop 源提交所在版本已经另有异步扫描任务、
可见性代次及扫描令牌。本批不复制整套扫描实现：使用原刷新入口，并在附件写入前后比较可见目录签名。
目录变化时撤下未完成的附件并重建一次；强制恢复读取当前目录、保留演进经验和原工具加载基线。
不从冲突上下文引入与本次无关的 abort step-track 数据类。

保留 PR 4203 原有回归，另在既有 Skill 测试文件中覆盖发布分支强制恢复，以及写入期间真实重载目录的
变化场景。初轮 16 个受影响测试文件 399 项通过；适配收尾后整个 Skill 文件 43 项通过。最终联合回归
结果另见下方续记。不把原 PR 的 CI 结果当作本次发布分支已经验证。

本批包含可选的附件分组、技能目录附件与分段基础提示词接口；未设置这些选项的宿主保持原默认路径。
当前 Swarm 移植分支是否启用这些新选项，需要在后续宿主适配时核对，不能仅凭 core 移植宣称已启用。

最终联合回归：Windows / Python 3.13，第二批全部 16 个受影响测试文件加第一批 Todo、
TaskPlanningRail、skeleton 三个文件，477 项通过。覆盖分段基础提示词、分组与压缩恢复、最终请求检查、
Skills、记忆、工具目录、安全规则及沙箱 Todo 消费链。未执行全仓、Linux CI、真实模型或 JiuwenBox。
第二批相对第一批共 47 个文件，包含此实施说明；合入官方发布分支前必须先合第一批，再更新第二批基线。
