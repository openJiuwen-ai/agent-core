---
title: Team 扩展机制接入（契约层 + 成员侧接线）
author: zhanglongmin
author_email: zhanglongmin@huawei.com
author_note: 由 Git 首次新增记录 2ad759e70 补充（原位于 openjiuwen/agent_teams/docs/features/）
id: F_100_team-extension-wiring
type: F
modules:
- openjiuwen/agent_teams
files: []
designs: [D-20261125-1951-team-extension-mechanism]
design_note: 设计 D-20261125-1951 于 2026-11-25 迁入；方案与取舍记录在本文档正文
path_date: '2026-10-24'
path_topic: team-extension-mechanism_team-extension-wiring
path_date_note: 原稿 .agents/agent-docs/features/agent_teams/F_100_team-extension-wiring.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/agent_teams/F_100_team-extension-wiring.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: a01cf5bf0c6e2eec8dbf7e95cc6c567a634d1ca6
  migration_sha256: 6f0d5f8d8e59c0e71eee17d9357ef9931931e28746d27fbfc4ba0fe2901342d6
- migration_source: .agents/agent-docs/features/agent_teams/F_100_team-extension-wiring.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: a01cf5bf0c6e2eec8dbf7e95cc6c567a634d1ca6
  migration_sha256: 6f0d5f8d8e59c0e71eee17d9357ef9931931e28746d27fbfc4ba0fe2901342d6
migration_source: .agents/agent-docs/features/agent_teams/F_100_team-extension-wiring.md
migration_revision: 517d3dffb1a7368ed02e4a32b9d00109243743d0
migration_blob: a01cf5bf0c6e2eec8dbf7e95cc6c567a634d1ca6
migration_sha256: 6f0d5f8d8e59c0e71eee17d9357ef9931931e28746d27fbfc4ba0fe2901342d6
---

# Team 扩展机制接入（契约层 + 成员侧接线）

- 日期：2026-10-24
- 关联设计：[D-20261125-1951-team-extension-mechanism](../designs/archive/D_20261125_1951_team-extension-mechanism/design.md)
- 范围：`agent_teams/extensions/`（新包）、`extensions/ops_build_handlers/`（平台目录）、`agent_teams/rails/`、`agent_teams/runtime/`、`agent_teams/tools/`、`agent_teams/spawn/`
- 需求来源：接入统一扩展框架（`core/events` 的 ExtensionEventBus + `core/extension` 的 Registry）的 Team 扩展机制——两个业务事件（`team.monitor_event` 监控事件通知、`team.build_policy` 协作规则构建）+ 只读 Team Ops 查询，并把各成员的构建与消费接到真实链路；工具扩展复用通用 `tool.call`（harness 侧尚不存在），本仓库无 Team 工具事件
- 事件契约文档：两个事件的插件侧契约手册（含使用方式与验证）见 core events 侧 [F_07 team.monitor_event](../../../openjiuwen/core/events/docs/features/F_07_team-monitor-event.md) 与 [F_08 team.build_policy](../../../openjiuwen/core/events/docs/features/F_08_team-build-policy.md)

## 背景 / Why

统一扩展框架（`ExtensionEventBus` + Registry）已落地，Team 需要定义两个业务事件的模型、匹配规则与
CORE 默认实现，提供只读 Team Ops 查询能力，并把各成员的 Policy 构建与监控事件消费接到真实链路上。
插件（USER/BUILTIN Handler）由此获得改写成员协作规则与订阅团队监控事件的能力。

## 已落地能力

### 契约层（`agent_teams/extensions/`，无 bus 时行为零变化）

- **模型与匹配**：`TeamMonitorEventInput/Output`、`TeamPolicyBuildInput/Output`、`TeamPolicyContext`
  （实际生效配置快照，含 base_prompt / swarmflow_enabled / expose_human_agents_to_teammates）；
  matcher 对齐框架 `MatchPatternFunc = (event_input, pattern) -> bool`，非法形态一律返回 False 不抛
  （bus 把 matcher 异常当注册错误）。
- **事件注册与校验器**：`register_team_event_types(bus)` 注册两个事件 + CORE；input/output validator
  落实事件的类型契约（监控事件允许 Output | None；Policy 构建必须返回 Output；空 Pattern 不能
  绕过 Input 类型校验）。handler 输出非法被框架隔离跳过、链落 CORE（遵循框架容错语义）。
- **默认 Policy 构建**：`build_default_policy_sections` 从 `TeamPolicyRail` 提取；leader 返回**全量**
  sections，配套双视图——`select_policy_prefix_sections`（bootstrap + extra，进系统提示词前缀）与
  `select_policy_disclosure_sections`（其余全部，经 `build_team` 披露）。插件追加的 section 落披露
  视图（前缀白名单保持最小）。`render_policy_sections` 与原 `build_leader_policy_disclosure` 同款渲染。
- **监控事件桥接**：`TeamMonitorEventBridge`——容量 1024 有界队列、非阻塞入队（coordination 回调
  不等待）、满丢弃计数、独立消费任务、stop 时 cancel+await+积压计丢弃；stop 自身被取消时经
  `Task.cancelling()` 区分并传播调用方取消。
- **Ops 与 resolver**：`team_ops_build_handler`（平台目录 `extensions/ops_build_handlers/team.py`）
  注册 `ops.build` BUILTIN（空 pattern——框架 ops.build matcher 只放行空 pattern），`ops.team` 十个
  只读方法（info/members/member/tasks/task/task_dependencies/messages/message/policy_context/list），含
  AND 筛选、timestamp+message_id 降序分页、服务端游标（关联 session/team/filters，不一致报错）、
  hide_dm 可见性、任务归属校验。数据源经 `TeamResourceResolver` 协议注入；`DatabaseResolver` +
  `BackendTeamReadView` 为生产实现——**统一数据库路径**：view 直连 db 与 team_name（不依赖
  TeamBackend 或活跃 Agent），`team_exists`（静态表轻查询）判定团队存在，团队停止后查询不受影响；
  跨 session 可见性是 capability 语义——session_id 只选 view 绑定哪套动态表、不做访问门（知道
  team_name 即可只读查询），无会话上下文仍不解析；`RuntimePoolResolver` / `GlobalRunnerPoolResolver`
  已删除（解析不依赖 pool）。任务/消息五个查询方法（tasks/task/task_dependencies/messages/message）
  另收可选 `session_id`：省略 = 调用方 session，显式传 = 读该团队在另一 session 的历史记录——
  `(team_name, session_id)` 唯一定位一套动态表（task_id / message_id 跨 session 同名歧义消解），
  消息游标绑定 resolved session（跨 session 旧游标报错）；静态表三方法与 `policy_context` 不加
  （静态表跨 session；构建快照天然"当前"）。当前团队与 policy context 的调用范围绑定（contextvar，嵌套恢复/异常解除）。
- **`ops.team.list()`**：全量团队发现面——`TeamDao.list_teams()` 静态表轻投影（team_name /
  display_name / leader_member_name / created / updated_at，不含 desc/prompt 重字段，created 升序）+
  `MemberDao.count_members_by_team()` 一次 GROUP BY 聚合出 member_count；`TeamSummary` 为返回模型。
  全局语义（无 session 作用域）：停止的团队与运行中的一并列出——这是插件发现自己从未见过事件的
  团队的入口。不带任务统计（动态表按 session 归属，不撒谎）、**不带运行态字段**（设计缩减，见
  关键决策 10）。实现注意：handler 内部函数名用 `list_teams` 而注册名用 `"list"`——在
  `_build_team_methods` 作用域定义名为 `list` 的函数会遮蔽内建 `list()` 并经闭包污染同作用域
  其余方法体里的 `list(...)` 调用。

### leader 侧接线

- **bus 注入**：`TeamRuntimeManager.set_extension_bus(bus)`（可选，None = 无扩展零开销）；冷路径
  统一经 `_inject_extension_bus` 把 bus 种进 `spec.build_context.extras`（`TeamHandleKey.EXTENSION_BUS`），
  derive 复制携带到 rail 与 tool 工厂；COLD_RECOVER 依赖 `runtime_spec.build_context` 回填机制覆盖。
- **桥接生命周期**：`ActiveTeam.monitor_event_bridge` 字段；`_apply_action` 冷路径挂载（listener 注册
  先于消费任务启动）、`stop_team` 与 `finalize` stop 分支拆除（pause 保留——pause 不是 stop）；
  `delete_team` force 路径走 `stop_team` 自动覆盖。
- **rail 惰性构建门**：`TeamPolicyRail(extension_bus=...)`——无 bus 构造期同步构建（与原行为逐字
  一致）；有 bus 构造期只存目标与快照，`before_model_call` 经 `build_team_policy_sections`（bind
  快照 + trigger + 校验）构建，lock + ready 双检幂等，失败上抛（成员准备失败，无静默回退）。
- **披露接链**：`BuildTeamTool(extension_bus=...)`——invoke（async）内经构建入口组装披露（context
  快照带本次建队落定的实际值，如 `hitt_enabled` 从结果读回），渲染文本存 `data["policy_disclosure"]`，
  同步的 `render_for_llm` 只展示；无 bus 走原现场渲染。压缩重注入不受影响（历史文本原样重注入）。
- **外部 CLI / 三方 harness 成员接链**：`external_cli_spawn._build_member_system_prompt`
  从 `spec.build_context` extras 读 bus（leader 构建时注入、随 spec 走，零新传递链）；有 bus 时 sections
  经 `build_team_policy_sections`（`workspace_prompt_variant="external"`）构建，插件改写随
  `build_team_member_system_prompt(sections=...)` 渲染进 CLI 成员的 system prompt；无 bus 保持原
  现场装配。外部成员的 TeamAgent shell 走 `setup_agent` 的 `member_runtime` 分支——**不构建
  DeepAgent、不挂任何 rail**，因此 `_build_member_system_prompt` 是外部成员 Policy 的唯一构建点，
  不存在与 shell rail 的重复触发。
- **inprocess teammate 接线**：`inprocess_spawn` 用 leader 的**同一个 spec 对象** configure 成员，
  manager 种进 `spec.build_context.extras` 的 bus 经 configurator 的 per-member `derive` 天然到达
  成员的 rail / tool 工厂——无需专属通道，本项工作为验证收口（全链合同测试：manager 注入 →
  `spec.build()` → rail 惰性构建；derive 保 bus 单测）+ 在 `inprocess_spawn` 落注释保护该隐式链
  （在该处重建 spec 会静默丢掉 bus）。宿主未给 spec 设 `build_context` 时保持无扩展（本地默认）。
- **宿主接线面**：`Runner.set_team_extension_bus(bus)` classmethod——宿主在 bus 初始化（事件注册 +
  ops.build）后一次调用即达全部冷构建路径；`DatabaseResolver(db_factory)`——Ops namespace 的 resolver，
  factory 收目标 session_id、返回已 initialize 的共享单例（`get_shared_db` 按 connection_string，引擎
  创建不落进每次查询路径），宿主未配置团队存储时 factory 返回 None（一切解析为不可用）。

## 关键决策

1. **CORE 直读绑定而非经 `ops.team.policy_context()`**：两者读同一份 contextvar 快照；直读使 CORE
   不依赖 team Ops namespace 是否注册（设计字面是"CORE 和 Handler 通过 ops 读取"，语义等价）。
2. **`TeamPolicyContext` 十字段**（设计列七字段 + base_prompt / swarmflow_enabled /
   expose_human_agents_to_teammates）：三项同样是"实际生效配置"，CORE 构建必需，Ops 暴露无害。
3. **去掉 `(EventInput)` 继承**：框架的 `EventInput` 是 `object` 别名，继承等于继承 object（pylint
   R0205）；类型关系由注解表达。
4. **一次构建、两个视图**：CORE 对 leader 返回全量，rail 取前缀视图、`build_team` 取披露视图——
   F_76"同一套 sections、两个投递时机"的直接实现；插件 section 落披露（前缀白名单仅 bootstrap/extra）。
5. **同步 render 约束的解法**：`render_for_llm` 是同步契约、构建链是 async——构建挪进 invoke（设计
   "建队时等待 Policy 构建完成"正是该时点），render 只拼接。
6. **bus 放 `TeamRuntimeManager`**：与 `TeamInfra` setter 注入同构、桥接生命周期所有权对齐、多
   Runner 兼容；排除进程级全局 holder（违背框架"宿主持有"模型，多 bus 场景含糊）。
7. **统一数据库路径而非降级路径**：resolve 时经宿主 factory 拿库直连构造 view，pool 彻底退出解析
   （只留运行态标注用途）。原 `RuntimePoolResolver` 经 pool entry 取 backend 的唯一贡献是递 db 与
   team_name 两个属性，且 db 是 `get_shared_db` 的进程级单例——活跃与否拿到的本就是同一实例；统一后
   只有一条路径，无活跃/停止两套逻辑漂移。
8. **缺表读空而非建表**：读路径零 DDL——动态表只在 session 绑定（团队运行时 bind 路径）时创建；
   view 的动态表查询前经 `has_cur_session_tables`（只读 inspector 存在性检查，跨后端）判缺，未跑过
   团队的 session 读到空数据（列表空 / 单查 None）而非 missing-table 异常，读路径也不留任何空表。
9. **显式 session_id 不做"最近关联"猜测**：归属无持久正向记录（动态表后缀是单向哈希），省略一律
   绑定调用方 session，跨 session 历史读取显式传参。
10. **`list` 不带运行态字段（对原遗留设计的缩减）**：原方案给 TeamSummary 加 pool 标注
   （running / paused / stopped），实现时砍掉——运行态归 `team.monitor_event` 事件流管（活跃团队
   一有动静插件就收到事件，事件驱动维护自己的运行态），list 补的盲区恰恰是"从未见过事件的
   停止团队"（对它们运行态无意义）；DB 的 `updated_at` 已是粗粒度活跃信号。pool 标注的成本
   （pool provider 注入链：惰性槽位读取、不代创建约束、结构化协议）为一个可由事件流替代的
   便利字段买单，不值。list 的职责边界由此定为**发现全集**，纯静态表作答。

## 拒绝的方案

- Team 侧进程级 `set_event_bus`/`get_event_bus` 全局 holder——框架刻意不做全局 bus（"宿主必须串行
  Build"），全局 holder 会让多 Runner / 子进程边界含糊。
- `TeamAgentSpec` 加 bus 参数——Spec 不持运行时引用（模块铁律）；bus 经 `BuildContext.extras`
  （live handle 通道，messager/backend 同款）注入。
- matcher 内抛异常表达非法 Pattern——框架把 matcher 异常当注册错误（EVENTS_MATCH_INVALID），
  Team matcher 全部防御式返回 False。
- 桥接 stop 用 `except CancelledError: pass`——无法区分"自己请求的 consumer 取消"与"stop 自身被
  取消"，后者被吞会丢失调用方取消信号；用 `Task.cancelling()` 区分。
- pool entry 优先 + 无 entry 时降级 DB-only——两条路径各自维护 view 构造与可见性细节，漂移风险；
  统一后只有一条。`team_session` 归属关联表——归属证据已在数据本身（session 的动态表里有该团队的行
  即关联），建表是重复记账，还引入写入点完整性与存量回填问题。

## 验证基线

- `tests/unit_tests/agent_teams/extensions/`（契约 + wiring）+ `tests/unit_tests/extensions/ops_build_handlers/`：
  含真 `ExtensionEventBus` 端到端（注册 → USER handler → trigger → 链/短路/`to(CORE)`/校验器/容错）、
  桥接全生命周期（含取消传播）、内存 DB + db_factory 的 resolver、leader rail 惰性构建与前缀视图、
  `build_team` 披露经链（插件 section 到达 leader）、无活动 session 的缺表读空；显式 session_id
  透传与消息游标 session 绑定、同一团队双 session 动态表隔离；`list` 全量轻投影 + member_count
  聚合（含零成员团队）+ 无团队存储返回空，handler 侧透传且不经 session 解析。
- 全量 `agent_teams` 回归：失败分布与 stash 基线一致（存量：coordination/observability 环境缺依赖
  等），零新增；`test_team_policy_rail.py` 74 个存量用例不动即绿（无 bus 分支逐字一致）。
- ruff / pylint 干净（存量告警除外）。

## 已知遗留

- **子进程 teammate**：依赖统一框架的"进程分发"（spawn payload 携带扩展加载指令 + 子进程自 init
  Registry），agent-core 单侧不可闭环；当前 fast path 保证其行为正确（本地默认）。
- **通用 `tool.call` 接入**：事件在 harness 侧尚不存在（dev guide 已写目标位置示例），Team 侧无从接入。
- **错误码分类打磨**：task/message 查无、归属不符、team 不可访问等"查无此物"场景现统一报
  `AGENT_TEAM_STATE_INVALID`（132006），语义不贴但 reason 明确、测试不锁码；AGENT_TEAM 段缺
  NOT_FOUND 形态码（其他段有 `AGENT_TOOL_NOT_FOUND` 先例），待观测分类有真实需求时新增
  `AGENT_TEAM_RESOURCE_NOT_FOUND` 并分类收拾。
- **跨 session 只读行为变化**：读取层统一数据库路径后，跨 session 只读从报错（"not accessible in
  this session"）变为可查（capability 语义），宿主文档需知情。
- 平台侧设计仓的实现记录回填随该仓自行同步（本仓库不引用其文档编号）。


## 策略构建的兼容入口

团队 rail 的状态投递与策略构建分开维护：共享基类保留恢复、任务跟踪和消息投递行为，
导出的 `TeamPolicyRail` 通过扩展层组装实际 section 集合。
`extensions/policy.py` 的 `build_default_policy_sections` 是默认 CORE 构建器；
接入总线时必须经过 `build_team_policy_sections`，在首次模型调用前完成异步构建。

`member_messaging`、`member_subtasks` 取运行时实际能力开关；`bootstrap_mode` 和
`bound_group_name` 一并进入只读的 `TeamPolicyContext`，由扩展处理器和默认构建器共用。
leader 的前缀白名单包括 bootstrap、prebuilt、bound-group 与调用方 extra；
披露视图必须排除这些前缀，保留扩展处理器追加的协同约定。
framework 模式的内联策略同样取扩展链输出，不走另一条直接构建路径。
该模式在构造期同时检查内联 renderer 和 tracker 的策略投递能力；旧版缺少任一端时明确拒绝，
不把策略写入无人消费的字段。旧版 backend 未提供成员消息或子任务 getter 时省略对应快照参数；
新版提供这些接口后，两条策略构建路径统一读取实际生效值。

`build_team` 披露只发生在成功路径。HITT 读本次建队实际生效值；有总线时披露在
异步 `invoke` 中构建并写入 `data["policy_disclosure"]`，同步渲染不再重建默认策略。
其他角色在 spawn 时确定全量静态集合，外部 CLI 接收同一构建链的结果。
