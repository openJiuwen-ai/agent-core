---
id: D-20261113-0933-orchestration-and-worker
type: D
title: SwarmFlow 编排与单次 Worker 执行
slug: orchestration-and-worker
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-13'
updated: '2026-11-16'
domain: core
modules:
- swarmflow
tags: []
scope: SwarmFlow 编排、普通与专家 Worker 执行、验证与 Fork 进度投影
files:
- openjiuwen/agent_teams/workflow/tool_swarmflow.py
- openjiuwen/agent_teams/workflow/runner.py
- openjiuwen/agent_teams/workflow/backends/team_worker_backend.py
- openjiuwen/agent_teams/workflow/backends/expert_specs.py
- openjiuwen/agent_teams/workflow/backends/avatar_session_backend.py
- openjiuwen/agent_teams/workflow/engine/journal.py
- openjiuwen/agent_teams/harness/team_harness.py
- openjiuwen/agent_teams/harness/async_tools.py
- openjiuwen/agent_teams/workflow/worktree.py
- openjiuwen/agent_teams/workspace_layout.py
- openjiuwen/core/session/agent_team.py
- openjiuwen/agent_teams/workflow/engine/primitives.py
- openjiuwen/agent_teams/workflow/engine/progress.py
- openjiuwen/agent_teams/schema/events.py
supersedes:
- D-20261111-1704-progress-events
related:
- SDD-0030
- SDD-0007
- SDD-0005
- SDD-0017
- SDD-0014
- SDD-0004
- jiuwenswarm/SDD-0028
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-11-16'
  basis: 本会话用户确认按 agent-core 已实现范围归档；归档日期为本次管理操作，不补录历史审批或验收，原实施和验证记录保留其历史基线。
path_topic: orchestration-and-worker
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
supersedes_pending:
- D-20261107-1635-swarmflow-agent-group-expert-worker
supersedes_note: 本地整理稿提出此项替代，但官方原稿 SDD-0030 仍为 draft 且无反向声明。本次保留提议，待专题承接核实后登记正式替代。
---

# SwarmFlow 编排与单次 Worker 执行

## 1. 设计定位与阅读说明

本文依据 agent-core 当前代码补录设计。实施沿革和执行证据见关联 F。 [Swarmflow 引擎与 Worker 运行时规约](../../../specs/agent_teams/S_18_swarmflow-engine-and-worker.md) · [Agent Teams 架构](../../../architecture/agent-teams/architecture.md)

## 2. 总体方案与设计边界

覆盖 F_27 引入编排的骨架、F_36 单次 TeamHarness 改造与 SDD-0007 对应 F 记录的 Worker 名册解耦，以及专家模板选型、验证轮次和 Fork 父子关系的 Team 进度投影。并发限额、嵌套防护、模型选项及 journal/WAL 继续各自维护。

## 5. 详细设计

### 编排与 Worker 执行分工

SwarmflowTool 把运行交给后台任务，runner 解析脚本、组装引擎与 backend。引擎负责原语编排及结果校验，Team backend 负责模型、成员配置和 Worker 执行。历史轻量 DeepAgent 方案是引入编排时的实现。当前原生 Worker 走 `TeamHarness.run_once`，结构化输出由 `StructuredOutputTool` 收集。 [tool_swarmflow.py](../../../../../openjiuwen/agent_teams/workflow/tool_swarmflow.py) · [runner.py](../../../../../openjiuwen/agent_teams/workflow/runner.py) · [team_worker_backend.py](../../../../../openjiuwen/agent_teams/workflow/backends/team_worker_backend.py) · [team_harness.py](../../../../../openjiuwen/agent_teams/harness/team_harness.py)

**原生单次 Worker 的结构化输出收尾。** `agent()` 带 schema 时，backend 为本次原生 Worker 装配 `StructuredOutputTool` 和 `StructuredOutputFinishRail`。提交工具先校验 schema 再捕获参数。Rail 在 `after_tool_call` 收到无异常的 `structured_output` 调用时请求结束本轮，backend 以工具捕获内容作为结构化结果。校验失败的工具调用把错误交还模型，可在本轮修正。整个轮次未捕获有效提交时，backend 抛出可重试的 `BackendError`。引擎的重试会重新执行该次 `agent()` 的 Worker 尝试，默认最多额外两次。每次尝试前检查 pause/stop 信号，后端失败后发现预算耗尽则结束重试。backend 返回结构化结果后，引擎仍按请求的 schema 和结果模型做最终校验，校验失败时将反馈传给下一次尝试。

此处覆盖带 schema 的原生单次 Worker。无 schema 的单次 Worker 走自由文本路径。外部 CLI Worker 和有状态 avatar 会话使用各自的回合装配。 [工具与 Rail](../../../../../openjiuwen/agent_teams/tools/structured_output_tool.py) · [引擎重试](../../../../../openjiuwen/agent_teams/workflow/engine/primitives.py) · [SDD-0004 §5.2 原设计取舍](../D_20260616_swarmflow-nested-workflow-and-hardening/design.md#52-结构化输出从机制断循环否决改提示词)

### 进度、结果与资源责任

运行中的工作流进度投影为 Team 事件，后台完成后由异步工具链交付结果。单次 Worker 退出时清理本次拥有的运行资源。调用键稳定性和恢复日志见各自专题。 [tool_swarmflow.py](../../../../../openjiuwen/agent_teams/workflow/tool_swarmflow.py) · [team_worker_backend.py](../../../../../openjiuwen/agent_teams/workflow/backends/team_worker_backend.py) · [async_tools.py](../../../../../openjiuwen/agent_teams/harness/async_tools.py)

### Worker 身份、名册与宿主依赖

`agent()` 的 Worker 身份由 run 前缀、label 和调用路径键派生。它用于工作区、结构化工具的 owner 及轨迹归属。单次 Worker 的执行路径不登记协作名册，不写成员状态，也不启动常驻成员协调循环。当前 `SwarmflowTool → run_swarmflow → TeamWorkerBackend` 会传宿主 `team_backend`，用于模型池、模型组和外部 CLI 模型等查询。SDD-0007 记录移除该注入时的历史实现，现行约束是单次 Worker 与协作名册写入解耦。 [Worker backend](../../../../../openjiuwen/agent_teams/workflow/backends/team_worker_backend.py) · [runner](../../../../../openjiuwen/agent_teams/workflow/runner.py)

### 会话与存储边界

原生 Worker 为单次执行构造 `TeamSession`，`TeamHarness.run_once()` 从中创建独立 AgentSession。传入团队 session ID 时沿用该 ID；无 ID 时由 `TeamSession` 生成。创建 Worker backend 时尝试捕获当前 session 的 KV runtime，子会话沿用该 runtime，并按团队 ID 与 Worker card ID 设置缓存作用域。子会话不共享团队流写入器，执行自己的 `pre_run()` 和 `post_run()`。正常进入收尾时，`post_run()` 调用 checkpointer 提交 AgentSession 状态；单次 Worker 的会话结束 hook 再尝试释放其 KV 缓存。团队会话标识和状态持久化与协作名册写入各自独立。 [TeamHarness](../../../../../openjiuwen/agent_teams/harness/team_harness.py) · [TeamSession](../../../../../openjiuwen/core/session/agent_team.py) · [AgentSession](../../../../../openjiuwen/core/session/agent.py) · [KV 生命周期](../../../../../openjiuwen/agent_teams/kv_cache/kv_cache_harness_session_lifecycle_hook.py)

单次 `agent()` 不维护跨轮次的 avatar 会话。`agent_session()`、`human_session()` 由独立的 AvatarSessionManager 维护。上述原生 child session 路径适用于原生 Worker，外部 CLI Worker 使用自己的外部回合和资源收尾。 [avatar 会话](../../../../../openjiuwen/agent_teams/workflow/backends/avatar_session_backend.py)

### 工作区与执行资源收尾

Worker 从工作区布局帮助函数取自己的 workspace。声明 worktree 时，仅将执行 cwd 切到工作副本。命中已有独立 workspace 时按现行规则建立链接，因权限无法建链接时沿用独立目录。单次执行收尾不回收成员工作区；团队目录清理和 worktree 清理各自负责其范围。

进入 `NativeHarness.run_once()` 的调用收尾后，NativeHarness 尝试卸载本次工具。外层 Worker backend 在调用返回或异常时尝试释放 Harness、清理生命周期 hook，并在外层 `finally` 处理 worktree。出现改动、提交、hook 管理或无法核实的 worktree 时保留工作副本。 [工作区布局](../../../../../openjiuwen/agent_teams/workspace_layout.py) · [NativeHarness](../../../../../openjiuwen/agent_teams/harness/native_harness.py) · [Worker worktree](../../../../../openjiuwen/agent_teams/workflow/worktree.py)

### 专家 Worker 与会话模板

#### 专家来源与选型

`agent(options={"agent_template": "成员裸名"})` 从团队专家表选择专家。构建期以成员名把 `TeamAgentSpec.predefined_members` 的人设与 `agents` 的原生模板快照配对，排除 Leader、人类和 Bridge 等协作角色。缺少能力快照的原生预定义成员跳过。外部运行时成员可以入表，执行门控会给出明确错误。预装表未命中时，如果宿主传入专家目录、会话已绑定专家团且具备 Worker 基座，则从绑定组按需装配并缓存；装配不要求成员先进入团队名册。由 Core 从已有配置派生专家避免维护第二份专家声明。 [专家表与按需加载](../../../../../openjiuwen/agent_teams/workflow/backends/expert_specs.py)

引擎先检查 `agent_template` 值的类型。后端检查裸成员名、专家存在性和运行时支持，`agent_template` 与 `agent_type` 同时指定时优先报告互斥错误。专家门控发生在分配 worktree 或启动 Worker 前，门控错误为不可重试错误。省略该参数走普通 Worker 路径。 [引擎选项校验](../../../../../openjiuwen/agent_teams/workflow/engine/primitives.py) · [Worker 门控](../../../../../openjiuwen/agent_teams/workflow/backends/team_worker_backend.py)

#### 能力与工作区

专家快照替换普通 Worker 的能力基座，构造时清空静态 `tools` 列表，由模板装配能力，同时保留基础 Rail、观测和 task-loop 配置。Rail 自注册工具仍可存在，Skill 可见性沿用 Worker 规则。专家人设置于引擎交付协议前，带 schema 时继续使用 `structured_output`。执行仍走独立 Worker 工作区，沿用本设计的会话和名册边界。 [能力装配](../../../../../openjiuwen/agent_teams/workflow/backends/team_worker_backend.py)

#### 有状态会话、缓存与进度

`agent_session()` 在打开 avatar 时复用专家门控，采用专家 spec 和人设，`human_session()` 拒绝该选项。首次实际建会话记录模板。成功完成至少一轮后，存活 avatar 禁止切换模板。若首轮失败且 avatar 已打开，下一轮可以改写锁定值，现有 avatar 不会随之重建。Fork 子会话继承构造选项，也可在 Fork 时显式覆盖；上下文继承范围见[有状态会话 Fork D](../../active/D_20260817_swarmflow-session-fork/design.md)。 [会话与首轮锁定](../../../../../openjiuwen/agent_teams/workflow/engine/primitives.py) · [avatar 能力装配](../../../../../openjiuwen/agent_teams/workflow/backends/avatar_session_backend.py)

非空 `agent_template` 进入调用签名，便于同 prompt 的不同专家分别匹配缓存。`AGENT_STARTED` 携带 `agent_template` 和可用的 `display_name`，Team 桥接透传两者。显示名从已装配的专家表读取，按需加载的首次开始事件可能早于后端查找，因此显示名可为空。跨仓展示及联调沿革见历史 SDD-0030。 [调用签名](../../../../../openjiuwen/agent_teams/workflow/engine/journal.py) · [事件投影](../../../../../openjiuwen/agent_teams/workflow/tool_swarmflow.py)

### 验证与 Fork 进度事件

引擎通过进度接收器交给 `WorkflowObserver`，由观察器累计事件并触发转发。`SwarmflowTool` 将字段投影为 `WorkflowProgressTeamEvent`，以 `WORKFLOW_PROGRESS` 发布到启动或恢复本次运行时捕获的团队会话主题，并附带运行 ID 和执行者标识。桥接逐项传递验证字段以及 `parent_session_id`、`member_name`。 [进度模型](../../../../../openjiuwen/agent_teams/workflow/engine/progress.py) · [Team 事件桥接](../../../../../openjiuwen/agent_teams/workflow/tool_swarmflow.py) · [Team 事件结构](../../../../../openjiuwen/agent_teams/schema/events.py)

这些是运行中的进度事件。配置 Team 消息器时由桥接异步发布，引擎无需等待投递。团队协调处理器只播报它识别的里程碑，验证轮次和 Fork 关系由结构化事件的订阅方消费。 [进度观察器](../../../../../openjiuwen/agent_teams/workflow/observer.py) · [团队协调处理器](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/workflow.py)

#### 验证轮次

`VERIFY_STARTED` 在 reviewer 扇出前发出，携带按扇出顺序排列的标签、角色、阈值和 `verify_id`。ID 由结构调用路径及该轮并行块即将使用的序号派生。并行同名轮次靠路径区分，同路径的顺序轮次靠序号区分。恢复时结构位置相同即可复用同一 ID。结算时 `VERIFY_COMPLETED` 携带同一 ID、结论、`verify_votes`，以及通用 `outcome` 中的序列化完整验证结果。

每票按扇出顺序保留，`name` 与对应 reviewer 节点的 label 对齐，有节点 ID 时也可用 `agent_id` 关联。条目还包含 `kind`、`role`、`decision`、`score`、`feedback` 和 `voted`。判定票映射为 `"pass"` 或 `"fail"`，评分票通过 `score` 表达，缺失或无效的票仍保留条目并标记 `voted=false`。未取得节点 ID 时 `agent_id` 为空。新事件使用 `verify_completed`，`verify_settled` 保留给历史事件的兼容消费。投票判定仍见[验证原语 D](../../proposals/D_20260826_swarmflow-verify-primitive/design.md)。 [验证事件产生位置](../../../../../openjiuwen/agent_teams/workflow/engine/primitives.py)

#### Fork 父子关系

Fork 子会话的 `AGENT_STARTED` 携带 `parent_session_id`，其值在 Fork 时取父会话的 avatar 成员名，消费方用父会话事件中的 `member_name` 关联。同 label 会话因此可以区分。父会话在首轮预留成员名，命中恢复缓存时也会执行这一步。若 Fork 时父会话尚无成员名，子会话的父标识为空。普通非 Fork 会话的父标识同样为空。F_100 保留曾用 label 的历史记录。上下文捕获与回退见[有状态会话 Fork D](../../active/D_20260817_swarmflow-session-fork/design.md)。 [父标识来源](../../../../../openjiuwen/agent_teams/workflow/engine/primitives.py)

## 8. 验证设计与通过条件

用模拟模型跑一次普通与结构化 Worker，观察引擎调用 backend、输出校验、进度和结果到达，并核对正常和异常路径的 Worker 资源清理。 [test_worker_backend.py](../../../../../tests/unit_tests/agent_teams/workflow/test_worker_backend.py)

验收同时核对单次 Worker 在成功与失败后都没有新增团队名册行，宿主模型查询仍可使用，child session 的 cache scope 按 Worker 区分，工具卸载与 worktree 收尾分别完成。对独立 workspace 回退和已有 worktree 的复用分别取证。

进度验证覆盖扇出前开始事件、同轮 ID、逐票与 reviewer 节点匹配、同 label 并发、未投状态，以及 Fork 子会话和普通会话的父标识。Team 桥接应保留这些字段。参考[既有进度事件用例](../../../../../tests/unit_tests/agent_teams/workflow/test_verify_fork_progress_events.py)。

专家场景覆盖预装表与按需加载、非法成员或互斥选项在资源分配前失败、最小能力与结构化输出、模板签名区分、会话锁定和 Fork 继承，以及事件字段投影。 [专家表用例](../../../../../tests/unit_tests/agent_teams/workflow/test_expert_specs.py) · [会话锁定用例](../../../../../tests/unit_tests/agent_teams/workflow/test_agent_session_model_lock.py) · [进度字段用例](../../../../../tests/unit_tests/agent_teams/workflow/test_engine.py)

## 10. 评审与设计修订

本次登记为补录草案。历史审批和验收事实以可追溯记录为准。

2026-11-13，按本会话确认吸收 SDD-0007 涉及的现行身份、名册和会话存储边界。

2026-11-13，按本会话确认将验证与 Fork 的进度事件并入编排设计，原验证记录随 F_100 保留。

2026-11-16，将 SDD-0030 的 agent-core 现行专家 Worker 设计并入本设计。原文与历史验证保留在归档入口，F_118 保留实际实施证据。

## 11. 参考与交接

- jiuwenswarm 的验证轮次、逐票结果与 Fork 父子标识见[SwarmFlow Web verify/fork D](../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20260922_swarmflow-verify-fork-observability/design.md)。


- 实施记录 [F_36 swarmflow worker 改用 TeamHarness + TeamHarness.run_once 非流式接口](../../../features/agent_teams/F_36_swarmflow-worker-teamharness-and-run-once.md)。
- 实施记录 [Swarmflow 多 Agent 工作流编排](../../../features/agent_teams/F_27_swarmflow-workflow-orchestration.md)。
- 实施记录 [Worker 去团队成员化](../../../features/agent_teams/F_44_swarmflow-worker-not-teammate-no-db.md)。
- 历史设计 [SDD-0007 Worker 去团队成员化与会话存储解耦](../D_20260623_swarmflow-worker-decouple-from-team-db/design.md)保留当时的方案、取舍和验证记录。
- 关联设计 [SwarmFlow 脚本定义增强与 Claude Code 工具对齐](../D_20260622_swarmflow-script-enhancement-and-cc-alignment/design.md)。
- 实施记录 [F_100 验证与 Fork 进度事件](../../../features/agent_teams/F_100_swarmflow-verify-fork-progress-events.md)。
- 历史设计 [SwarmFlow 验证与 Fork 进度事件](../D_20261111_1704_progress-events/design.md)保留合并前方案和验证条件。
- 实施记录 [F_118 专家 Worker](../../../features/agent_teams/F_118_swarmflow-agent-template-expert-worker.md)。
- 历史设计 [SDD-0030 专家 Worker](../../proposals/D_20261014_swarmflow-agent-group-expert-worker/design.md)保留原方案、取舍、验收条件及跨仓联调记录。
