---
title: Schema Data Models
author: alan_cheng
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: S_12_schema-data-models
type: S
modules:
- openjiuwen/agent_teams
files: []
author_email: chengshuo5@huawei.com
---

# Schema Data Models

## Checkpoint `db_state` note

The per-team checkpoint bucket includes `db_state` in addition to
`spec`, `context`, `model_allocator_state`, and `lifecycle`.
Valid values are `pending_create`, `created`, and `cleaned`; runtime
dispatch uses this field when a session bucket exists but the team DB row
does not.

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/agent_teams/schema/blueprint.py`、`openjiuwen/agent_teams/schema/deep_agent_spec.py`、`openjiuwen/agent_teams/schema/team.py`、`openjiuwen/agent_teams/schema/events.py`、`openjiuwen/agent_teams/schema/status.py`、`openjiuwen/agent_teams/schema/stream.py`、`openjiuwen/agent_teams/schema/task.py` |
| 最近一次修订日期 | 2026-12-22 |
| 关联 feature | `F_05_lifecycle-finalize-relocation.md`（`MemberStatus.STOPPED` 新增）、`F_24_agent-time-awareness.md`（`TaskSummary.updated_at` 新增）、`F_38_team-teammate-worktree-isolation-agenttool.md`（`TeamRuntimeContext.worktree_path`）、`F_59_condition-named-task-state-machine-with-verify-gate.md`（条件命名 `TaskStatus` 状态机 + verify 闸）、`F_62_scheduled-dispatch-runtime-and-review-voting.md`（票表 + 轮数列 + `TASK_REVIEW_VOTE` + dispatch 能力上限）、`F_63_scheduler-message-templating-and-delivery-render.md`（消息表 `meta` 投递载荷列）、`F_65_runtime-idle-clock-stall-nudge.md`（`TeamAgentState.idle_since` 运行时 idle 时钟 + 两个停滞阈值 spec 字段）、`F_69_cwd-workspace-project-root-separation.md`（`DeepAgentSpec.cwd` / `project_root` 与 workspace 分离）、`F_78_steering-batch-quota-hook.md`（`TeamAgentSpec.steer_batch_size`）、`F_79_team-scoped-skill-library-and-visibility.md`（team 成员的 `skills` / `enable_skill_discovery` 落 build_spec 前被清空）、`F_118_task-scoped-member-lifetime.md`（`MemberStatus.DORMANT` + `retire_target`）、`F_119_scheduled-completion-handoff-via-note.md`（任务行 `summary` 列与改派 / 重置清空）、`F_128_scheduled-member-subtasks.md`（任务行 `parent_task_id` / `created_by` 列、`IN_PROGRESS → BLOCKED` 挂起、`max_subtask_depth`）。其余条目见 `docs/features/`、`F_129_task-revision-and-staleness.md`（任务行 `revision` / `observed_revision` / `parent_revision` / `change_notes`、`TaskUpdatedEvent.revision`、版本快照） |

## 范围 / 边界

本规约钉死 `agent_teams/schema/` 子模块的全部数据模型与它们与运行时之间的边界。
覆盖：

1. **顶层装配蓝图**（`blueprint.py`）：`TeamAgentSpec` / `LeaderSpec` /
   `TransportSpec` / `StorageSpec`，以及 transport / storage 注册表。
2. **DeepAgent 侧 Spec**（`deep_agent_spec.py`）：`DeepAgentSpec` /
   `SubAgentSpec` / `RailSpec` / `BuiltinToolSpec` / `WorkspaceSpec` /
   `SysOperationSpec` / `VisionModelSpec` / `AudioModelSpec` /
   `ProgressiveToolSpec` / `TeamModelConfig`。
3. **团队声明与运行时上下文**（`team.py`）：`TeamSpec` / `TeamRole` /
   `TeamLifecycle` / `TeamRuntimeContext` / `TeamMemberSpec` /
   `MemberOpResult`。
4. **跨进程事件**（`events.py`）：`TeamTopic` / `TeamEvent` /
   `BaseEventMessage` 子类家族 / `EventMessage` 包装。
5. **状态机枚举**（`status.py`）：`MemberStatus` / `ExecutionStatus` /
   `TaskStatus` / `MemberMode`，以及对应的合法转移表与
   `is_valid_transition`。
6. **Team 流式输出扩展**（`stream.py`）：`TeamOutputSchema` —— `OutputSchema`
   子类，扩 `source_member` / `role`，不污染 core 层。
7. **任务返回模型与写路径结果包装**（`task.py`）：`TaskSummary` /
   `TaskDetail` / `TaskListResult` / `NewTaskSpec` 以及 `TaskOpResult` /
   `TaskCreateResult` / `GraphMutationResult`。

不在本规约内：

- Spec → Runtime 之间的实际**装配链路**（哪个 manager 怎么消费）：见
  `S_01_public-api-and-spec-flow.md` 与 `S_02_team-agent-architecture.md`。
- 协调协议、coordination 状态机、消息总线传输细节：见 `S_03` / `S_06` / `messager/`。
- 模型分配策略实现（`models/allocator.py`）：见 `S_11_models-pool-and-allocation`，schema
  只暴露 `model_pool` / `model_pool_strategy` / `model_router` 字段。
- session 持久化路径与 per-team namespace 读写入口：见 `S_04_session-and-recovery.md`，
  本规约只钉**入桶字段形状**。

## 不变量

下列条目在 schema 层任意时刻必须为真。每条都可单点反例验证 —— 违反就是 bug。

### I-1 Spec 必须 JSON 可序列化

`TeamAgentSpec` / `DeepAgentSpec` / 子 spec 全部基于 pydantic `BaseModel`（少量
result 包装类基于 `@dataclass(frozen=True, slots=True)`）。`model_dump()` /
`model_dump_json()` 必须能 round-trip 出整份 spec。

唯一允许排除在序列化外的字段是：

- `TeamAgentSpec.agent_customizer`（`Field(..., exclude=True)`）—— 平台适配器注入
  rails/tools 的回调，仅 in-process spawn 模式下可用，定义为不可跨进程。

任何新增字段如果持有 `Runner` / `Session` / 文件句柄 / 已实例化的 Manager，
**就不该放 Spec**，应当下沉到 Config / Manager / Runtime。

### I-2 Spec 不持有运行时引用

Spec 是**装配蓝图**，不是运行时容器。下列对象**禁止**作为字段类型出现在任何
Spec 上：

- `Runner` / `AgentTeamSession` / `TeamAgent` / `DeepAgent`
- 已打开的文件句柄、socket、asyncio 队列
- 任何 manager 实例（`SpawnManager` / `CoordinationManager` / ...）

判定标准：dump 出去的 JSON 字符串能否在另一台机器上被 `model_validate_json`
构造回原始语义？不能 → 这字段不该在 Spec 上。

### I-3 Spec → build() → Runtime 单向流

每个 Spec 类提供 `build()`（或 `build_card()`，如 `SysOperationSpec`），输出
对应的运行时对象。运行时对象**不**回写 Spec，也不持有 Spec 引用以触发反向
变更。热更新走 session + resume 路径，不靠污染 Spec。

### I-4 注册表是基础设施 Spec 的唯一桥

`TransportSpec.build()` 和 `StorageSpec.build()` 通过 `_TRANSPORT_REGISTRY` /
`_STORAGE_REGISTRY` 解析 `type` 字符串。**禁止**绕过注册表直接 import 具体 Config
类构造 —— 这破坏插件化语义。新后端走 `register_transport(name, cls)` /
`register_storage(name, cls)`。

`_ensure_builtin_infra_registered()` 是延迟登记，幂等：第一次调用注入内置
`inprocess` / `pyzmq` / `sqlite` / `postgresql` / `mysql` / `memory`，后续
no-op。`RailSpec` 和 `BuiltinToolSpec` 走同样模式，但注册表已换成 provider 形态
（`_RAIL_PROVIDER_REGISTRY` / `_TOOL_PROVIDER_REGISTRY`，见 [[F_32]]），由
`ensure_builtin_elements_registered()` 延迟填充。

### I-5 `model_pool` 与 `model_router` 互斥

`TeamAgentSpec._validate_pool_router_exclusive` 强制：同时配置两者直接
`ValueError`。`router` 是 `pool` 的便利输入形态，`build()` 时通过
`ModelRouterConfig.to_pool_entries()` 展开成 `model_pool`，并把
`model_pool_strategy` 强制设为 `"router"`。下游所有路径只见 pool。

### I-6 `enable_hitt` 是能力上限

`TeamAgentSpec._validate_hitt_consistency` 在 `build()` 时强制：

- `enable_hitt=False` 且 `predefined_members` 含任一 `HUMAN_AGENT` →
  `StatusCode.AGENT_TEAM_CONFIG_INVALID`。
- `enable_hitt=True` 且无 predefined `HUMAN_AGENT` → 允许（动态 spawn 路径）。

`build_team` 工具自身的 `enable_hitt` 可**下调**这个上限到 `False`，但**不能**
在 Spec 关时单方面打开。

### I-7 保留名约束

`_validate_reserved_names()` 强制：

- Leader 的 `member_name` 不可在 `RESERVED_MEMBER_NAMES - {DEFAULT_LEADER_MEMBER_NAME}`
  中（即 `user` / `human_agent` 禁用，但默认 `team_leader` 允许 leader 自用）。
- `predefined_members` 的非 `HUMAN_AGENT` 成员的 `member_name` 不可落入
  `RESERVED_MEMBER_NAMES` —— `HUMAN_AGENT` 角色的 HITT 自动注入路径例外。

### I-8 Spawn 模式与 transport 默认匹配

`TeamAgentSpec._default_transport_for_spawn_mode` 在 validation 阶段补默认：
`spawn_mode="inprocess"` 且 `transport is None` → 自动设 `TransportSpec(type="inprocess")`。
`spawn_mode="process"` 不补默认 —— 调用方必须显式声明跨进程后端（如 `pyzmq`），
否则 teammate spawn 会失败。

理由：dump 出去的 spec 必须**自描述**实际使用的 transport，不依赖运行时补全。

### I-9 Leader 模型必须可解析

`_validate_leader_model_resolved` 强制：当 `team_spec.model_pool` 非空时，
leader 必须在 build() 完成前拿到一个可用的 `TeamModelConfig`：

- `ModelAllocator.allocate(model_name=leader.model_name)` 返回非空，或
- `agents['leader'].model` 显式配置非空。

否则用 `StatusCode.AGENT_TEAM_CONFIG_INVALID` 抛错并附带可执行的 remediation
列表（"set leader.model_name to ... / configure agents['leader'].model / switch
strategy to round_robin"）。**禁止**让错误延迟到首次 LLM 调用。

### I-10 状态转移必须查表

`MemberStatus` / `ExecutionStatus` / `TaskStatus` 的合法转移由
`MEMBER_TRANSITIONS` / `EXECUTION_TRANSITIONS` / `TASK_TRANSITIONS` 三张静态
字典定义，写路径必须经 `is_valid_transition(current, new, transitions)` 校验。
**禁止**在业务代码里 hard-code "from X to Y is fine"。

### I-11 PAUSED ≠ STOPPED ≠ SHUTDOWN

三个非 BUSY 的 quiescent / terminal 状态语义严格分开：

| 状态 | 来源 | runtime 是否在跑 | 团队是否解散 | 可经哪些转移恢复 |
|---|---|---|---|---|
| `PAUSED` | round 自然结束（persistent + idle） | 否 | 否 | `READY` / `RESTARTING` / `SHUTDOWN_REQUESTED` / `SHUTDOWN` / `ERROR` / `STOPPED` |
| `STOPPED` | 外部 `stop_coordination`（team 仍 live） | 否 | 否 | `READY` / `RESTARTING` / `SHUTDOWN_REQUESTED` / `SHUTDOWN` / `ERROR` |
| `SHUTDOWN` | 永久退出 | 否 | 否（DB row 留着，仅 `RESTARTING` 可复活） | `RESTARTING` |
| `DORMANT` | 任务内联成员按 `options.lifetime="dormant"` 退场（F_118） | 否 | 否（留在名册） | `RESTARTING`（**仅点名唤醒**：`recover_member`）/ `SHUTDOWN`（leader `shutdown_member` 直落） |

差异**不在"runtime 跑没跑"**——四者都意味着协程已退出，区分点在**为什么退出、谁能叫醒**：
PAUSED 是 lifecycle 驱动的 round-end idle；STOPPED 是 manager.finalize / 外部
stop_team 主动 tear-down；SHUTDOWN 是逻辑退场（`shutdown_self` / 失败累积）；DORMANT 是
**有意的休眠**——与 PAUSED / STOPPED 的本质差别是 `recover_team` 冷恢复**不会**自动复活它，
只有显式点名（单播 / 多播 `send_message`、调度器交接、interact `@name`）经
`recover_member` 的 `DORMANT→RESTARTING` CAS 才唤醒；与 SHUTDOWN 的差别是它不是终态。
这个区分让 leader 在 pause / stop 路径上能向持久层 (`team_member.status`) 写出
**为什么** teammate runtime 不在了，使 `recover_team` 重启决策有数据基础。

`STOPPED` 的引入背景见 F_05：lifecycle finalize 决策权从 `CoordinationKernel`
搬到 `TeamRuntimeManager` 时，stop 路径需要区分"团队解散"和"team live、runtime
被外部 stop 拆掉"两种语义，原 PAUSED 一锅端的写法盖不住后者。

不要继续给 `MemberStatus` 加新枚举来"区分细微情形"，新增情形先证明现有 PAUSED /
STOPPED / RESTARTING / ERROR / DORMANT 不能覆盖。DORMANT 通过了这道证明：它要求"冷恢复
不复活、点名才复活"，而 PAUSED / STOPPED 的契约恰恰是下个 run cycle 自动复活（`S_03` 机制 17）。

### I-12 两枚举各管各的层

| 枚举 | 模块 | 描述 |
|---|---|---|
| `TeamLifecycle`（temporary / persistent） | `schema/team.py` | **静态**团队类型，写在 spec 里 |
| `RuntimeState`（running / paused） | `runtime/pool.py` | **运行时**对象池中 team 的状态 |

`TeamLifecycle` 是装配数据，跨进程序列化；`RuntimeState` 是 pool 的 in-memory
状态，不进 spec。两个枚举不要混用、不要互转。

### I-13 `TeamOutputSchema` 不污染 core

`TeamOutputSchema` 继承 `core.session.stream.OutputSchema`，**只在 team 层**新增
`source_member: str | None` 与 `role: TeamRole | None`。规则：

- core 层不感知这些字段，非 team 路径产出的 chunk 仍是裸 `OutputSchema`。
- 升级语义只发生在 team 路径的 `StreamController` 入口 ——
  `TeamOutputSchema.from_output(base, source_member=..., role=...)` 构造新实例，
  原 `base` 不被 mutate（DeepAgent 内部对象身份保留）。
- `(source_member, role)` 是一对：`source_member` 是 producer 的 `member_name`，
  `role` 是它在 team 中的角色（`LEADER` / `TEAMMATE` / `HUMAN_AGENT`）。`TeamRole`
  是 `str` 枚举，pydantic 序列化得到字符串值，跨进程兼容。
- inprocess 模式下，`SpawnManager` 通过
  `StreamController.add_chunk_observer` 把 teammate chunk fan-out 到 leader 的
  `stream_queue`；subprocess 模式不做转发（chunk 留在 teammate 进程内）。

### I-14 `EventMessage` 是事件总线唯一传输形态

跨进程事件统一用 `EventMessage` 包装：`event_type`（`TeamEvent.*` 字符串） +
`payload`（具体 `BaseEventMessage` 子类的 `model_dump()`） + `sender_id`。
发布端 `EventMessage.from_event(concrete_event)`，订阅端 `event_msg.get_payload()`
反向解包到具体子类。

`_EVENT_TYPE_MAP` / `_EVENT_CLASS_MAP` 双向表是 single source of truth；新增事件
类型必须**同时**在 `TeamEvent` 加常量、写 `BaseEventMessage` 子类、登记到
`_EVENT_TYPE_MAP`。漏一个就是悬空事件。

### I-15 Topic 命名收敛

`TeamTopic.build(session_id, team_name)` 是构造 topic 字符串的唯一入口。格式
固定为 `session:{session_id}:team:{team_name}:{topic.value}`。**禁止**散落
`f"session:{...}:..."` 字符串拼装。

### I-16 Session checkpoint 状态按 team 分桶

session checkpoint 全局状态根上有一个 `teams` namespace：
`state["teams"][team_name] = {spec, context, model_allocator_state, lifecycle, checkpoints}`。
同一 session 可承载多个 team 的状态。

读写一律走 `runtime/metadata.py` 的 `read_team_namespace` /
`merge_team_namespace` / `write_team_namespace` / `remove_team_namespace`，
**禁止**直接在 root 上 `update_state({"spec": ...})` —— 那会把不同 team 的状态
踩烂。

## 接口契约

### blueprint.py

#### `TransportSpec`

| 字段 | 类型 | 默认 | 含义 |
|---|---|---|---|
| `type` | `str` | required | 注册表 key（内置：`inprocess` / `pyzmq`） |
| `params` | `dict[str, Any]` | `{}` | 透传到目标 Config 类的额外参数 |

`build() -> BaseModel`：调 `_ensure_builtin_infra_registered()`，从
`_TRANSPORT_REGISTRY` 解析 `type`；merge `{"backend": self.type, **self.params}`，
再 `model_validate`。未知 `type` → `ValueError`，错误信息列出已注册类型。

#### `StorageSpec`

字段同 `TransportSpec`（`type` / `params`）。`build()` merge
`{"db_type": self.type, **self.params}` 后 `model_validate`。内置：`sqlite` /
`postgresql` / `mysql` / `memory`。

#### `LeaderSpec`

| 字段 | 类型 | 默认 | 含义 |
|---|---|---|---|
| `member_name` | `str` | `"team_leader"` | leader 在 team 中的成员名 |
| `display_name` | `str` | `"Team Leader"` | UI 展示名 |
| `desc` | `str` | `t("blueprint.default_desc")` | 公开描述（仅进他人花名册 / `list_members`） |
| `prompt` | `str` | `""` | 私有系统提示词（仅进自己 prompt；leader build 时定死） |
| `model_name` | `Optional[str]` | `None` | 池模式下指定从哪一组 / 哪一条路由取 endpoint；`round_robin` 忽略 |

`LeaderSpec` / `TeamMemberSpec` / `BridgeMemberSpec` 共享基类 `MemberSpecBase`
（`member_name` / `display_name` / `desc` / `prompt` / `model_name`），公开 `desc` 与私有
`prompt` 的二分定义一次。

#### `TeamAgentSpec`

| 字段 | 类型 | 默认 | 含义 |
|---|---|---|---|
| `agents` | `dict[str, DeepAgentSpec]` | required | 必须含 `"leader"` key；可选 `"teammate"` |
| `team_name` | `str` | `"agent_team"` | 团队名（与 session 一同决定 topic 路由前缀） |
| `lifecycle` | `str`（取 `TeamLifecycle` 值） | `TEMPORARY` | 静态团队类型 |
| `teammate_mode` | `str` | `"build_mode"` | teammate 是否需 leader 审批：`build_mode` / `plan_mode` |
| `spawn_mode` | `str` | `"process"` | `process` / `inprocess` |
| `leader` | `LeaderSpec` | `LeaderSpec()` | leader 身份块 |
| `predefined_members` | `list[TeamMemberSpec]` | `[]` | 预声明成员；HITT 视角下含 `HUMAN_AGENT` |
| `agent_group_name` | `Optional[str]` | `None` | 本 Team 由哪个 AgentGroup 组建（宿主写入）；`spawn_expert` 据此从本 spec 的 `agents[成员]` 与预定义成员拉起同类型实例，spec 里没有的团内成员按需从已安装的包加载（F_125） |
| `model_pool` | `list[ModelPoolEntry]` | `[]` | LLM endpoint 池 |
| `model_router` | `Optional[ModelRouterConfig]` | `None` | 单端点路由便利输入；与 `model_pool` 互斥 |
| `model_pool_strategy` | `Literal["round_robin", "by_model_name", "router"]` | `"round_robin"` | 分配策略；`router` 在 `model_router` 设时强制 |
| `team_mode` | `Literal["default", "predefined", "hybrid"] \| None` | `None` | 默认派生：非 HUMAN_AGENT predefined 非空→`hybrid`，否则 `default`；`predefined` 显式 |
| `transport` | `Optional[TransportSpec]` | `None` | inprocess spawn 时自动补 `TransportSpec(type="inprocess")` |
| `storage` | `Optional[StorageSpec]` | `None` | 缺省走 `DatabaseConfig()` 默认；sqlite 无 connection_string 时回填 `get_agent_teams_home() / "team.db"` |
| `worktree` | `Optional[WorktreeConfig]` | `None` | 跨成员 worktree 隔离配置 |
| `workspace` | `Optional[TeamWorkspaceConfig]` | `None` | 共享工作空间配置 |
| `metadata` | `dict[str, Any]` | `{}` | 用户自定义透传字段 |
| `enable_hitt` | `bool` | `False` | HITT 能力上限开关 |
| `language` | `Optional[str]` | `None` | 通过 `resolve_language` 归一到内置语言之一 |
| `agent_customizer` | `Optional[Callable]` | `None`（exclude） | 仅 inprocess spawn 可用的 DeepAgent 改造回调 |
| `memory` | `Optional[TeamMemoryConfig]` | `None` | 团队级 memory 配置 |
| `enable_permissions` | `bool` | `False` | Team-specific permission control；为 True 时 teammate 挂 `TeamPermissionRail` 替代 `TeamToolApprovalRail` |
| `enable_swarmflow` | `bool` | `False` | swarmflow 能力闸：True 时给 leader 挂 `swarmflow` 工具与 worker 基 spec 派生管道 |
| `swarmflow_concurrency` | `ConcurrencyLimits` | `ConcurrencyLimits()` | L1/L2/L3 并发上限；build 期 `validate_swarmflow_concurrency` |
| `swarmflow_budget` | `Optional[int]` | `None` | leader 级 token 上限，跨 run 共享；build 期校验 `>= 1` |
| `progressive_tool` | `bool` | `False` | swarmflow worker 渐进式工具暴露 opt-in；True 时 worker 基 spec 写 `ProgressiveToolSpec(enabled=True)`；与单 Agent 全局开关无关；仅 `enable_swarmflow` 时有效（`F_113`） |

方法：

- `build() -> TeamAgent`：构造 `TeamSpec` / `TeamRuntimeContext` / `TeamAgent`，
  在内部跑 `_validate_reserved_names` / `_validate_hitt_consistency` /
  `_validate_leader_model_resolved`，提前 build allocator 并把 leader 的
  `Allocation` 通过 `agent.attach_model_allocator(...)` 注入。
- `resolve_db_config()`：物化 `DatabaseConfig`，sqlite 无 connection_string 时
  回填默认路径 —— 与 `build()` 走同一逻辑，给 runtime manager 不构造 TeamAgent
  也能查到 storage handle。
- `_validate_pool_router_exclusive`（model_validator）：见 I-5。
- `_default_transport_for_spawn_mode`（model_validator）：见 I-8。

注册表入口：

- `register_transport(name: str, cls: type[BaseModel])`
- `register_storage(name: str, cls: type[BaseModel])`

### deep_agent_spec.py

#### `TeamModelConfig`

| 字段 | 类型 | 默认 | 含义 |
|---|---|---|---|
| `model_client_config` | `ModelClientConfig` | required | LLM 客户端配置 |
| `model_request_config` | `Optional[ModelRequestConfig]` | `None` | 请求配置（temperature 等） |

`build() -> Model`：构造 `Model(model_client_config=..., model_config=...)`。

#### `DeepAgentSpec`

字段（节选关键）：

| 字段 | 类型 | 默认 |
|---|---|---|
| `model` | `Optional[TeamModelConfig]` | `None` |
| `card` | `Optional[AgentCard]` | `None` |
| `system_prompt` | `Optional[str]` | `None` |
| `tools` | `Optional[list[ToolCard \| BuiltinToolSpec]]` | `None` |
| `mcps` | `Optional[list[McpServerConfig]]` | `None` |
| `subagents` | `Optional[list[SubAgentSpec]]` | `None` |
| `rails` | `Optional[list[RailSpec]]` | `None` |
| `enable_task_loop` | `bool` | `False` |
| `enable_async_subagent` | `bool` | `False` |
| `add_general_purpose_agent` | `bool` | `False` |
| `max_iterations` | `int` | `15` |
| `workspace` | `Optional[WorkspaceSpec]` | `None` |
| `skills` | `Optional[list[str]]` | `None` |
| `enable_skill_discovery` | `bool` | `False` |
| `sys_operation` | `Optional[SysOperationSpec]` | `None` |
| `language` | `Optional[str]` | `None` |
| `prompt_mode` | `Optional[str]` | `None` |
| `vision_model` | `Optional[VisionModelSpec]` | `None` |
| `audio_model` | `Optional[AudioModelSpec]` | `None` |
| `enable_task_planning` | `bool` | `False` |
| `restrict_to_sandbox` | `bool` | `False` |
| `auto_create_workspace` | `bool` | `True` |
| `completion_timeout` | `Optional[float]` | `600.0`（NativeHarness 的慢轮次告警阈值；`None` 禁用告警） |
| `progressive_tool` | `Optional[ProgressiveToolSpec]` | `None` |
| `approval_required_tools` | `Optional[list[str]]` | `None` |

`build() -> DeepAgent`：解析所有子 spec → `create_deep_agent(...)`。子 spec 的
build 顺序：`workspace` → `vision_model` / `audio_model` → `rails`（依赖
workspace）→ `subagents`（依赖 parent_model + language）→ `sys_operation`（注入
`Runner.resource_mgr`）→ `tools`（`BuiltinToolSpec` 转 Tool 实例，`ToolCard`
透传）。

#### `SubAgentSpec`

| 字段 | 类型 | 默认 |
|---|---|---|
| `agent_card` | `AgentCard` | required |
| `system_prompt` | `str` | required |
| `tools` | `list[ToolCard \| BuiltinToolSpec]` | `[]` |
| `mcps` | `list[McpServerConfig]` | `[]` |
| `model` | `Optional[TeamModelConfig]` | `None` |
| `rails` | `Optional[list[RailSpec]]` | `None` |
| `skills` | `Optional[list[str]]` | `None` |
| `workspace` | `Optional[WorkspaceSpec]` | `None` |
| `sys_operation` | `Optional[SysOperationSpec]` | `None` |
| `language` | `Optional[str]` | `None` |
| `prompt_mode` | `Optional[str]` | `None` |
| `enable_task_loop` | `bool` | `False` |
| `max_iterations` | `Optional[int]` | `None` |
| `factory_name` | `Optional[str]` | `None` |
| `factory_kwargs` | `dict[str, Any]` | `{}` |

`build(*, parent_model, language) -> SubAgentConfig`：`model` 缺省走 parent；
tool / rail / sys_operation 与 `DeepAgentSpec.build()` 同模式。

#### `RailSpec`

| 字段 | 类型 |
|---|---|
| `type` | `str`（注册表 key） |
| `params` | `dict[str, Any]` |

`build(*, language, workspace=None, context=None) -> AgentRail`：先
`ensure_builtin_elements_registered()`，再从 `_RAIL_PROVIDER_REGISTRY` 取 provider
（class registry `_RAIL_TYPE_REGISTRY` 已删，见 [[F_32]]）；`context=None` 时合成一个
只带 `language` + `workspace` 的最小 `BuildContext`。`type=="core.skill_use"` 且未传
`skills_dir` 时由 provider 从 workspace 的 `skills` 节点解析 + 默认 CLI 目录
（`~/.openjiuwen/workspace/skills`、`~/.claude/skills`）——**这是单 agent / subagent
路径**，[[F_79]] 未改动它。

注册：`@harness_element` 声明（`harness/manifest/builtin_elements.py`）。内置 `core.*`
rail 见该模块；team 侧另有 `agent_teams/rails/elements.py` 声明的 7 个 `core.team.*`。

**team 成员例外**：`AgentConfigurator` 在写 `build_spec` 时把 `skills` 置空、
`enable_skill_discovery` 置 `False`，使通用 `core.skill_use` 的自动挂载条件不成立，
改挂 `core.team.skill_use`（`TeamSkillUseRail`）。`agent_spec.skills` 不丢弃——它作为
成员 `skills-visibility.json` 的 seed allow-list 进 team rail 的 params。见 [[F_79]]
与 [[S_13]]。

#### `BuiltinToolSpec`

字段同 `RailSpec`。`build(*, language, tool_id=None) -> Any`：从
`_TOOL_TYPE_REGISTRY` 解析；`language` / `tool_id` 在签名里时自动注入。
内置（可选）：`web_search` / `web_fetch`。

注册：`register_tool_type(name, cls)`。

#### `WorkspaceSpec`

| 字段 | 类型 | 默认 | 含义 |
|---|---|---|---|
| `root_path` | `str` | `"./"` | workspace 根路径 |
| `language` | `str` | `"cn"` | workspace 语言 |
| `stable_base` | `bool` | `False` | 为 True 时由调用方将 `root_path` 重写到 `{repo_root}/.agent_teams/workspaces/`，避免 worktree 清理一同抹掉 |

`build() -> Workspace`。`stable_base` 的路径重写**不在 `build()` 内部完成**，由
`agent_configurator` 在装配过程中完成。

**workspace ≠ cwd**（见 [[F_69]]）：`WorkspaceSpec` 只描述"这个 agent 的产物目录"。
shell 执行点与相对路径基准是 `DeepAgentSpec.cwd`，项目身份锚点是
`DeepAgentSpec.project_root`，两者都缺省为 workspace 根（单 agent 下三者同值）。
team 成员由 `agent_configurator` 把 cwd 指向项目目录或隔离 worktree，workspace 保持
成员私有——**不要**再通过改写 `root_path` 来搬动成员的工作目录。

#### 其余叶子 Spec

- `VisionModelSpec` / `AudioModelSpec`：pydantic 镜像对应 dataclass，`build()`
  透传字段构造。
- `SysOperationSpec`：`build_card() -> SysOperationCard`；写入
  `Runner.resource_mgr` 由调用方完成（避免 schema 层依赖 Runner 单例）。
- `ProgressiveToolSpec`：声明式开关，`DeepAgentSpec._progressive_tool_kwargs`
  展开到 `create_deep_agent` 的 progressive 系列入参。

### team.py

#### `TeamSpec`

| 字段 | 类型 | 默认 |
|---|---|---|
| `team_name` | `str` | required |
| `display_name` | `str` | required |
| `leader_member_name` | `Optional[str]` | `None` |
| `language` | `Optional[str]` | `None` |
| `metadata` | `dict` | `{}` |
| `model_pool` | `list[ModelPoolEntry]` | `[]` |
| `model_pool_strategy` | `Literal["round_robin", "by_model_name", "router"]` | `"round_robin"` |

由 `TeamAgentSpec.build()` 物化，**只读**地传给 `TeamRuntimeContext`，不作为
公共构造入口。

#### `TeamMemberSpec`

| 字段 | 类型 | 默认 |
|---|---|---|
| `member_name` | `str` | required |
| `display_name` | `str` | required |
| `role_type` | `TeamRole` | `TEAMMATE` |
| `desc` | `str` | `""` |
| `prompt` | `str` | `""` |
| `model_name` | `Optional[str]` | `None` |

仅用于 `TeamAgentSpec.predefined_members`；不是运行时载体，spawn / restart 路径
不读它，读 DB。

#### `TeamRuntimeContext`

| 字段 | 类型 | 默认 |
|---|---|---|
| `role` | `TeamRole` | `LEADER` |
| `member_name` | `Optional[str]` | `None` |
| `desc` | `str` | `""` |
| `prompt` | `str` | `""` |
| `team_spec` | `Optional[TeamSpec]` | `None` |
| `messager_config` | `Optional[MessagerTransportConfig]` | `None` |
| `db_config` | `DatabaseConfig` | `DatabaseConfig()` |
| `member_model` | `Optional[TeamModelConfig]` | `None` |
| `worktree_path` | `Optional[str]` | `None` |
| `permissions_override` | `Optional[dict[str, str]]` | `None` | Per-member permission narrowing from `spawn_teammate.permissions`；flat `{tool_name: level_string}` dict，由 `narrow_permissions` 收紧基础配置 |
| `agent_template_spec` | `Optional[dict[str, Any]]` | `None` | 按专家模板拉起的本地成员的能力快照，`build_context_from_db` 从 `options.agent_template.snapshot` 读回（F_125） |
| `template_external_cli` | `Optional[ExternalCliAgentSpec]` | `None` | 按专家模板拉起的外部 CLI 成员的启动配置，从 `options.agent_template.external_cli` 读回（F_125） |

是 **Spec → Runtime 的边界**。`build()` 出来的对象（messager config、db
config、allocator 给当前成员的 model 选择）封进 `TeamRuntimeContext`，传给
`TeamAgent.configure(spec, context)`。`TeamRuntimeContext` 自身不持有 live
session、live messager 实例 —— 只放配置，由 manager 拿配置去 `build()` /
`create_messager(...)`。

当成员启用 worktree 隔离时，只有 `worktree_path` 会跨 spawn 边界进入
`TeamRuntimeContext`，用于覆盖 teammate 的 cwd / workspace root。
`worktree_name` / `worktree_branch` / `head_commit` 属于 leader 宿主的生命周期
metadata，不属于 runtime context。

#### `MemberOpResult`

`@dataclass(frozen=True, slots=True)`。字段 `ok: bool` / `reason: str = ""`。
`__bool__` 转发到 `ok`，`success()` / `fail(reason)` 工厂。

`TeamBackend` 的 mutation 方法（`spawn_member` / `shutdown_member` / ...）返回
此对象，给 tool wrapper 把失败原因带回 LLM，而不是吞进日志。

#### 枚举

- `TeamLifecycle`（str enum）：`TEMPORARY = "temporary"` / `PERSISTENT = "persistent"`。
- `TeamRole`（str enum）：`LEADER = "leader"` / `TEAMMATE = "teammate"` /
  `HUMAN_AGENT = "human_agent"`。`HUMAN_AGENT` 是一等成员，但运行时不持
  DeepAgent 进程，仅持 `send_message` 工具，状态留在 `READY` 直到团队清理。

### events.py

#### `TeamTopic`

```
TEAM = "team"
TASK = "task"
MESSAGE = "message"
```

`build(session_id, team_name) -> str`：唯一 topic 构造入口（见 I-15）。

#### `TeamEvent`

不是 enum，是含字符串常量的容器类。常量分组：team lifecycle / member lifecycle
/ collaboration / messaging / task / worktree / workspace。新增事件类型必须同时
更新 `_EVENT_TYPE_MAP`。

完整列表（`agent_teams/schema/events.py:42-87`）：

- Team lifecycle：`team_created` / `team_cleaned` / `team_standby`
- Member lifecycle：`member_spawned` / `member_restarted` /
  `member_status_changed` / `member_execution_changed` / `member_shutdown` /
  `member_canceled`
- Collaboration：`plan_approval` / `tool_approval_result`
- Messaging：`message` / `broadcast`
- Task：`task_created` / `task_updated` / `task_claimed` / `task_completed` /
  `task_cancelled` / `task_unblocked`
- Worktree：`worktree_created` / `worktree_removed`
- Workspace：`workspace_artifact_updated` / `workspace_conflict` /
  `workspace_lock_request` / `workspace_lock_response`

#### `BaseEventMessage` 与子类

公共字段：

| 字段 | 类型 | 含义 |
|---|---|---|
| `team_name` | `str` | 路由用 |
| `member_name` | `Optional[str]` | 成员级事件必填，团队级事件留空 |

每个 `TeamEvent` 常量对应一个 `BaseEventMessage` 子类，承载该事件的 payload
字段（如 `MemberStatusChangedEvent.old_status` / `new_status`，
`ToolApprovalResultEvent.tool_call_id` / `approved` / `feedback` /
`auto_confirm` 等，详见源码）。

#### `EventMessage`

| 字段 | 类型 |
|---|---|
| `event_type` | `str`（取 `TeamEvent.*`） |
| `payload` | `dict[str, Any]`（具体事件 `model_dump()`） |
| `sender_id` | `str`（默认 `""`，发布方节点 id，过滤自发自收用） |

方法：

- `from_event(event: BaseEventMessage)`：通过 `_EVENT_CLASS_MAP[type(event)]`
  反查 `event_type`；未注册类抛 `ValueError`。
- `get_payload() -> BaseEventMessage`：通过 `_EVENT_TYPE_MAP[event_type]` 反查
  目标类，`model_validate(payload)`。
- `serialize() -> bytes` / `deserialize(data: bytes) -> EventMessage`：UTF-8
  JSON 编解码，跨进程消息总线唯一通道。

### status.py

| 类 | 类型 | 用途 |
|---|---|---|
| `MemberStatus` | str enum | 成员状态机；见数据结构段 |
| `ExecutionStatus` | str enum | 任务执行状态机；见数据结构段 |
| `TaskStatus` | enum | 团队任务状态机 |
| `MemberMode` | str enum | `BUILD_MODE` / `PLAN_MODE`，控制 teammate 是否需 leader 审批 |
| `retire_target(lifetime, *, force)` | 纯函数 | 退场请求的终态解析：`"dormant"` 且非 force → `DORMANT`，否则 `SHUTDOWN`（F_118） |

每个状态机伴随转移表常量（`MEMBER_TRANSITIONS` / `EXECUTION_TRANSITIONS` /
`TASK_TRANSITIONS`），写路径必经
`is_valid_transition(current, new, transitions) -> bool`。

### stream.py

#### `TeamOutputSchema`

继承 `core.session.stream.OutputSchema`，新增字段：

| 字段 | 类型 | 默认 |
|---|---|---|
| `source_member` | `str \| None` | `None` |
| `role` | `TeamRole \| None` | `None` |

`from_output(base: OutputSchema, *, source_member: str | None, role: TeamRole | None = None) -> TeamOutputSchema`：
不可 mutate `base`，返回新实例。两字段同时为 `None` 表示 producer 不属于任何
team（如直接 streaming 的单 agent）。`role` 用 `TeamRole`（`str` 枚举）保持跨
进程序列化兼容。

升级路径：

1. team 路径下，`Runner.run_agent_team_streaming` 输出的所有 chunk 经
   `StreamController` 入口升级为 `TeamOutputSchema`，自动打 `(member_name, role)`。
2. inprocess spawn 模式下，`SpawnManager` 在 spawn 每个 teammate 时调
   `StreamController.add_chunk_observer`，把 teammate chunk fan-out 到 leader
   的 `stream_queue`，使 leader streaming 流出整团 chunk 序列。
3. subprocess spawn 模式不做 chunk 转发（chunk 留在 teammate 进程）；扩展点
   保留为 messager-driven observer。

### task.py

#### `TaskSummary`

| 字段 | 类型 |
|---|---|
| `task_id` | `str` |
| `title` | `str` |
| `status` | `str`（`TaskStatus.value`） |
| `assignee` | `Optional[str]` |
| `assignee_status` | `Optional[str]`（负责人此刻的 `MemberStatus.value`；仅任务未结束且负责人仍在名册时有值，读取时由名册投影填入，不持久化，见 `F_20261110_1912_view-task-names-the-assignee-and-its-status`） |
| `blocked_by` | `list[str]` |
| `updated_at` | `Optional[int]`（毫秒级 wall-clock 最近一次状态变更时刻） |

`view_task` 工具的 list / claimable 动作返回。`updated_at` 是路由/识别维度的轻字段
（一个 int，与 `status` / `assignee` 同级），让 list 视图能渲染相对时间；它不含 `content`
等重字段，不破坏 summary 的 lightweight 契约。

#### `TaskDetail`

新增 `note: Optional[str]`（F_118）与 `summary: Optional[str]`（F_119）：承担者的完成详情与一句话摘要，`get` 视图回带两者（`view_task(action='note')` 另以不含 `content` 的独立形态回带）。

`TaskSummary` 之外加：

| 字段 | 类型 |
|---|---|
| `content` | `str` |
| `reviewer` | `list[str]`（verify 闸的验证者，见 `TaskStatus` 状态机段） |
| `blocks` | `list[str]` |

`updated_at` 已在 `TaskSummary` 定义；其语义随 `status` 漂移 —— in_progress 时是开始执行时刻，
completed 时是完成时刻。

#### `TaskListResult`

`tasks: list[TaskSummary]` + `count: int`。

#### `NewTaskSpec`

`@dataclass(frozen=True, slots=True)`。字段 `task_id` / `title` / `content` /
`initial_status`（caller-supplied seed）。`mutate_dependency_graph` 在节点插入
后跑 refresh pass，可能把 `initial_status` 翻成 `PENDING` / `BLOCKED`。

#### 写路径结果包装

| 类 | 含义 |
|---|---|
| `TaskOpResult` | `{ok, reason}`；普通任务变更结果 |
| `TaskCreateResult` | `{task, reason}`；创建结果，`__getattr__` 透传到 wrapped task，让旧调用点 `result.title` 直接生效 |
| `GraphMutationResult` | `{ok, reason, refreshed_tasks}`；`mutate_dependency_graph` 输出 |

三者均提供 `success(...)` / `fail(reason)` 工厂、`__bool__` 接 `ok`。设计意图：
不丢 reason。

## 数据结构

### `MemberStatus` 状态机

合法转移（来自 `MEMBER_TRANSITIONS`）：

```
UNSTARTED  -> READY | SHUTDOWN | ERROR
READY      -> READY | BUSY | PAUSED | STOPPED | SHUTDOWN_REQUESTED | SHUTDOWN | ERROR
BUSY       -> READY | PAUSED | STOPPED | SHUTDOWN_REQUESTED | ERROR
PAUSED     -> READY | RESTARTING | STOPPED | SHUTDOWN_REQUESTED | SHUTDOWN | ERROR
STOPPED    -> READY | RESTARTING | SHUTDOWN_REQUESTED | SHUTDOWN | ERROR
RESTARTING -> READY | STOPPED | ERROR | SHUTDOWN
SHUTDOWN_REQUESTED -> SHUTDOWN | DORMANT | ERROR
SHUTDOWN   -> RESTARTING
DORMANT    -> RESTARTING | SHUTDOWN
ERROR      -> RESTARTING | READY | STOPPED | SHUTDOWN_REQUESTED | SHUTDOWN
```

退场请求只有一个状态（`SHUTDOWN_REQUESTED`），终态由成员行上的策略决定：
`retire_target(lifetime, force)`（`status.py`）——`lifetime == "dormant"` 且非 `force` → `DORMANT`，
其余 → `SHUTDOWN`。三处落终态的代码（机制 18 无 round 分支的 `shutdown_self`、`finalize_member`
的 `SHUTDOWN_REQUESTED` 分支、`MemberHandler` 的 `force`）都经它解析，见 F_118。
发起退场的 `shutdown_member` 也用同一函数算出终态，写进 `MemberShutdownEvent.target_status`
（`"shut_down"` / `"dormant"`，默认 `"shut_down"`）。成员侧对两种终态的处理完全相同（拆 runtime），
该字段只给名册 / 前端等观察者用：`dormant` 的成员仍在名册上，不能因收到退场事件就移除。

关键约束：

- `READY` 自转移合法（用于 ready→ready 的轻量心跳 / 状态广播）。
- `SHUTDOWN` 不是终态：可重新 `RESTARTING`（成员复活路径）。
- `DORMANT` 没有直达入边：只能由 `SHUTDOWN_REQUESTED` 自落（成员真正空闲时），不允许
  leader 直写——直写会拆掉刚开始的 round，见 F_118 拒绝的方案 C。
- 四组成员集合对 `DORMANT` 的归位：`MEMBER_SETTLED_STATUSES` 含（干完了）、
  `MEMBER_QUIESCENT_STATUSES` 含（没在动）、`MEMBER_DEPARTED_STATUSES` /
  `MEMBER_UNREACHABLE_STATUSES` 不含（仍在队、邮箱仍投递）。另有两处消费点按同一语义处理：
  `runtime.manager._MEMBER_FINALIZED_STATUSES` 含（成员自己写的终态，finalize 不覆写）；
  `message_dao.has_unread_messages` 把 DORMANT 收件人与 SHUTDOWN 同列豁免（未读在唤醒时才读，
  不算团队未完成的工作）。
- `BUSY` 不可直接 `SHUTDOWN`：必须经 `SHUTDOWN_REQUESTED` 或 `ERROR` /
  `READY`，避免硬中断进行中的任务。
- `STOPPED` 与 `PAUSED` 一样可直接 `RESTARTING`（`recovery_manager` 把
  `{PAUSED, STOPPED, ERROR, SHUTDOWN}` 视作"directly restartable"，
  `READY` / `BUSY` / `UNSTARTED` / `SHUTDOWN_REQUESTED` 才需要先归一到
  `ERROR` 再跳）。`STOPPED` 也从 active 成员快照中被过滤掉（与
  `UNSTARTED` / `SHUTDOWN` 同列），不会被当成 live teammate 误重启。

### `ExecutionStatus` 状态机

合法转移（来自 `EXECUTION_TRANSITIONS`）：

```
IDLE              -> STARTING
STARTING          -> RUNNING | CANCEL_REQUESTED | CANCELLING | FAILED | TIMED_OUT
RUNNING           -> CANCEL_REQUESTED | CANCELLING | COMPLETING | FAILED | TIMED_OUT
CANCEL_REQUESTED  -> CANCELLING | CANCELLED | FAILED | TIMED_OUT
CANCELLING        -> CANCELLED | FAILED | TIMED_OUT
CANCELLED         -> IDLE
COMPLETING        -> COMPLETED | FAILED | TIMED_OUT
COMPLETED         -> IDLE
FAILED            -> IDLE
TIMED_OUT         -> IDLE
```

设计意图：所有终态（CANCELLED / COMPLETED / FAILED / TIMED_OUT）都汇回
`IDLE` —— 同一成员可以连续承接多次任务，不必为新一轮额外构造状态对象。

### `TaskStatus` 状态机

**条件命名**：状态名描述任务此刻的"处境"，转换名描述"事件"。单张 `TASK_TRANSITIONS`
超集覆盖两种调度模式与两个可选闸。两模式的执行态统一为 `IN_PROGRESS`——自主模式成员
自领（`claim`）与调度模式调度器开始（`start`）是**进入同一个 `IN_PROGRESS` 的两条转换**，
模式差异属于转换而非状态；"已指派未开始"仍用 `PENDING(assignee)` 表达。`PLANNING` 是
执行前的 plan 闸，`IN_REVIEW` 是执行后的 verify 闸，两闸同构、可选、各带返工回环。

合法转移（来自 `TASK_TRANSITIONS`）：

```
PENDING      -> PLANNING | IN_PROGRESS | BLOCKED | CANCELLED
BLOCKED      -> PENDING | CANCELLED
PLANNING     -> PLANNING | IN_PROGRESS | PENDING | BLOCKED | CANCELLED   # 提交/驳回回环；approve 进 IN_PROGRESS
IN_PROGRESS  -> IN_REVIEW | COMPLETED | PENDING | BLOCKED | CANCELLED    # 有 reviewer 进 IN_REVIEW，无则直通 COMPLETED
IN_REVIEW    -> COMPLETED | IN_PROGRESS | PENDING | CANCELLED            # verify pass→COMPLETED，fail→IN_PROGRESS 返工
COMPLETED    -> (terminal)
CANCELLED    -> (terminal)
```

- **plan 闸**（`PLANNING`，仅 `MemberMode.PLAN_MODE`）：成员 `submit_plan` 把 `PENDING`
  预留进 `PLANNING`（或对已属自己的任务记录计划），leader `approve_plan` 走
  `PLANNING → IN_PROGRESS`——"计划批准"就是这条边（旧 `PLAN_APPROVED` 状态已消解为它）。
  驳回保持 `PLANNING`。`assign` 感知 mode：指派 plan_mode 成员落 `PLANNING`、build_mode 落
  `IN_PROGRESS`。`BUILD_MODE` 走 `PENDING → IN_PROGRESS → COMPLETED` 直通。
- **verify 闸**（`IN_REVIEW`）：任务配了 `reviewer`（`TeamTaskBase.reviewer`，JSON 结构化对象
  列表 `[{type, reviewer_id, instruction}]`，F_73；reviewer **不是**名册成员，调度器按 type 拉一次性
  harness 投票）时，成员"做完"经 `complete()` 分流落 `IN_REVIEW` 交验证（发 `TASK_SUBMITTED_FOR_REVIEW`，
  同一 UPDATE 里 `review_round += 1` 原子开新验证轮）。裁决按**生效分发模式**二分（F_62）：
  自主模式 reviewer 用 `verify_task(decision)` 首裁即决——pass→`COMPLETED`（解依赖，发
  `TASK_VERIFIED`）/ fail→`IN_PROGRESS`（返工，author 全程持有，发 `TASK_REVISION_REQUESTED`
  带 feedback）；调度模式 `verify_task` 只向 `team_review_vote_*` 追加一票（发
  `TASK_REVIEW_VOTE`），判定与翻转由 leader 调度器经 `settle_review` 完成（见 `S_22`）。
  守卫两模式相同：任务须 `IN_REVIEW`、caller ∈ reviewer 且 ≠ author。`reviewer` 由 leader 经
  `create_task` / `update_task` 指派，可多个；`max_review_rounds` 列（NULL → 团队默认）是
  验证返工轮数上限，超限后调度器升级 leader 而不再自动打回。
- **一成员至多一个活跃任务**：`get_other_active_task_id` 的活跃集 =
  `{PLANNING, IN_PROGRESS, IN_REVIEW}`，两模式统一。调度成员可持有多个 `PENDING(assignee)`
  排队，但同一时刻至多一个活跃任务。
- 调度模式的开工由 `TeamTaskManager.start_task(task_id)` 经 DAO CAS
  `WHERE assignee=? AND status='pending'` 落库（目标态镜像 `assign` 的成员 mode 感知：
  build → `IN_PROGRESS`、plan → `PLANNING`，DAO `start_task(to_status=...)` 参数化；**`resume_pending` 为真的任务一律
  `IN_PROGRESS`**——那是挂起后恢复，计划已批过，F_128），并发 `TaskStartedEvent`（`resumed` 取开工前的
  `resume_pending`，区分恢复与首次开工）。**一活跃限额在 DAO 的写锁临界区内裁决**：`TaskDao.start_task`
  在同一个 `DbSessions.write()` 块内先探测该成员（限任务所属团队）是否已有其他活跃任务、再执行
  CAS，命中即拒绝且任务保持 `PENDING`；管理器与调度器在锁外做的同名探测只是快速路径，
  同一成员的两个 `PENDING` 任务并发开工时恰一个成功（B_20261222_1701）。调用方是
  `agent/scheduling/TeamScheduler`（F_62，见 `S_22`）。
- `PLANNING` / `IN_PROGRESS` / `IN_REVIEW`（与终态一起）在 `TASK_DEPENDENCY_REJECT_STATUSES`
  里：已在推进的任务不可再被加前置依赖。编辑锁只锁 `IN_REVIEW`（验证期内容冻结）。
- **`IN_PROGRESS → BLOCKED` 的唯一调用方是成员拆子任务（F_128）**：`mutate_dependency_graph(suspend_parent=(task_id, owner))`
  在同一事务里先 CAS 挂起父任务（`WHERE status='in_progress' AND assignee=owner`，未命中整批回滚），再校验与写入
  父任务 `depends_on` 子任务的边——顺序不可调换，执行中的任务不能加依赖。挂起的父任务不在活跃集里，不占名额；依赖
  刷新在全部子任务终态（COMPLETED 与 CANCELLED 都解边）后把它放回 `PENDING`。因此 **`BLOCKED` 不再只表示"没开工"**：
  有未终态子任务的 `BLOCKED` 父任务是"做了一半、在等子任务"，`TeamTaskManager.reassign` 拒绝改派它（理由同两个闸被排除出
  `TASK_REASSIGNABLE_STATUSES`）；普通 `BLOCKED` 任务照旧可改派。挂起本身不发事件，子任务的
  `TaskCreatedEvent.parent_task_id` 标出被挂起的父任务；观测侧把它写成 `task.{id}.created` span 的
  `agentteam.task.parent_id`，轨迹据此与父任务恢复时的 `TaskStartedEvent.resumed` 推出父任务等待子任务的区间。
- 见 F_59（取代 F_58 的 `STARTED`）、F_62（投票 + 调度 runtime）、F_128（成员子任务）。

### 任务行 `parent_task_id` / `created_by` 列（F_128）

- `TeamTaskBase.parent_task_id`（nullable text）：子任务的父任务 id，由成员 `create_task` 从调用者的 `IN_PROGRESS`
  任务推出、写入，**不是模型参数**。NULL = 顶层任务（leader 创建）。深度 `depth(t)` = 沿父链的层数，顶层为 0，由
  `TeamTaskManager.task_depth` 计算并对照 `TeamAgentSpec.max_subtask_depth`。不建索引：子任务查询扫小看板，索引每次
  INSERT 都要付一次写放大。读点：`get_subtask_statuses`（单父任务的 `(task_id, status)` 投影，用于"是否有子任务 / 未终态
  子任务 / 级联取消"）、`get_parent_task_id`（单任务的父任务 id 投影，`task_depth` 沿父链逐层调用，不读整行）。
- `TeamTaskBase.created_by`（nullable text）：创建子任务的成员名。**只用于审计与展示**，任何权限、路由判断都不读它——
  leader 改派父任务后，结果应回到父任务的当前执行者，而不是创建者。NULL = leader。
- 两列随 `TaskGraphSpec` → `NewTaskSpec` 进 `mutate_dependency_graph`；`TaskSummary.parent_task_id` 与
  `TaskDetail.parent_task_id` / `subtasks` 回带给 `view_task`。老 session 的任务表由
  `engine._ensure_dynamic_table_indexes` 补列。
- `TeamTaskBase.resume_pending`（bool，非空，默认 false）：**挂起它的执行者还没恢复它**。成员拆子任务时与
  `IN_PROGRESS → BLOCKED` 同一条 CAS 置真；DAO `start_task` 在开工 CAS 里清掉（恢复只被消费一次）；`reassign_task` /
  `reset_task` 也清掉——换了人或重来的任务，下一次开工是普通开工，要走计划闸、收普通开工交接。不从"有没有子任务"
  推断：子任务关系是永久的，恢复只属于挂起它的那一次。同样随迁移补列。

### 任务版本 `revision` / `observed_revision` / `parent_revision` / `change_notes`（F_129）

- `revision`（int，默认 0）：标题或内容**真的变了**才在 `TaskDao.update_task` 的同一次写里加一（内容与当前正文相同不算；
  改派 / 验收人 / 依赖不算）。`TeamTaskManager.update_task` 只在加一时发 `TASK_UPDATED`，事件新增 `revision` 字段。
- `observed_revision`（int，默认 0）：**当前执行者确实被展示过的版本**，单调不回退、只对当前 assignee 生效
  （`TaskDao.observe_revision` 的 CAS 带 `assignee ==` 与 `observed < revision`）。推进点：调度模式模板邮件投递（渲染出的版本）、
  自主模式指派通知送达、执行者自己 `view_task(get)`；`claim_task` / `reassign_task` / `reset_task` 对齐为当前 `revision`
  （认领者取走的就是当时的版本、换人后新执行者的开工交接会展示当前版本）。派生判断"执行者有没看到的修改"
  = 有 assignee、未终态、`revision > observed_revision`，没有单独的通知标记列。
- `parent_revision`（int，默认 0）：子任务派生时父任务的 `revision`（成员 `create_task` 写入）。派生判断"相对父任务过期"
  = 未终态且 `父.revision > parent_revision`；父任务执行者用成员版 `update_task` 修改（顺带对齐）或 `confirm=true`（只对齐）。
- `change_notes`（text，JSON 列表 `[{revision, note, by}]`）：`update_task(change_note=...)` 随版本加一追加，保留为审计历史；
  推送只渲染执行者没看到的那段区间。
- **版本快照**（`SessionFileStore` 的 `KIND_TASK_REVISION`，路径 `tasks/<task_id>.r<N>.md`）：正文或新内容不短于
  `REVISION_DIFF_MIN_CHARS`（`schema/task.py`，2000 字符）、任务有执行者且它看到的就是当前版本时，覆写前把旧正文存为该版本快照，
  并删掉比 `observed_revision` 更旧的快照——只保留"执行者已看到的那一版"作差异基线。IO 失败只丢差异，不影响正确性。
- 四列随迁移补齐，老数据全为 0 / NULL，即"未修改、已看到"。`TaskSummary.stale_against`、`TaskDetail.revision` /
  `stale_subtasks` 回带给 `view_task`。

### 任务行 `summary` / `note` 列与成员 `options.lifetime`（F_118 / F_119）

- `TeamTaskBase.summary`（nullable text，F_119）：承担者 `member_complete_task(summary=...)` 的一句话
  完成摘要（交付了什么、主产物在哪），完整存储，只在渲染时截断（leader 终态摘要、上游列表）。
  写入语义与 `note` 相同：`complete()` / `_submit_for_review()` 传了就覆盖、不传保留。老 session
  的任务表由 `engine._ensure_dynamic_table_indexes` 补列。
- **归属变更清空**（F_119）：`TaskDao.reassign_task`（条件 `UPDATE` 的同一条 `values`）与
  `TaskDao.reset_task`（与 `assignee = None` 同处）把 `summary` / `note` 一并置空——完成说明属于
  前任承担者的那次交付。`update_task` 改内容保留 assignee，不清空。

- `TeamTaskBase.note`（nullable text）：承担者 `member_complete_task(note=...)` 的完成详情（F_119 起是 `summary` 背后的全文），随
  `complete()` / `_submit_for_review()` 同一事务落行；`TaskDetail.note` 回带、`view_task(get)` 渲染、
  调度交接模板经 `task.upstream_brief` 读上游的完成摘要（F_119 起不再是 note 全文）。**事件不带正文**（`TASK_COMPLETED` /
  `TASK_SUBMITTED_FOR_REVIEW` 仍只是唤醒信号，正文从行里现查，与 F_63 同一原则）。老 session
  的任务表由 `engine._ensure_dynamic_table_indexes` 补列（与 `reviewer` / `review_round` 同路）。
- `TeamMemberOptions.agent_template`（`MemberAgentTemplate | None`，F_125）：`spawn_expert` 拉起的成员
  来自哪个专家模板——`ref`（`{name, group}`）、`version`，以及本地成员的 `snapshot`（去掉
  `prompt_sections` 的 `AgentTemplateSpec` JSON）或外部 CLI 成员合并后的 `external_cli` 配置。成员只靠
  这一块重建，不再访问宿主目录。
- `TeamMemberOptions.lifetime`（`"shutdown"` / `"dormant"` / None）：任务内联成员的退场策略，
  落在既有 `options` JSON 列；`None` 为常驻。读点两个：调度器退场扫描
  （`MemberDao.list_retirable_members`）与成员自己的 `retire_target` 解析
  （`MemberDao.get_member_lifetime`）。

### 评审投票数据面（F_62）

- **动态票表 `team_review_vote_{session}`**（`TeamTaskReviewVoteBase`，
  `models._get_review_vote_model`；表名避开 `team_task_` 前缀：早期迁移函数靠前缀全扫判型，
  `review_vote` 不进 task 分支；2026-08-24 后迁移只扫当前 session 的
  `task`/`dependency`/`message` 3 张候选表（见 F_83 § 后续修复），`review_vote` 不在
  候选集，表名约定保留为历史一致）：
  `id`（自增 PK）、`team_name`（FK）、`task_id`、`review_round`、`reviewer`、`decision`
  （pass/fail）、`feedback`（可空）、`created_at`。复合索引 `(task_id, review_round)`。
  **追加写**：改票 = 再插一行，tally 取每 reviewer 最新一票（`get_review_votes` 按 `id` 升序）；
  旧轮票由 `review_round` 分区自然作废，全量留痕可审计。
- **任务行新列**：`review_round INT NOT NULL DEFAULT 0`（`submit_for_review` CAS 原子自增）、
  `max_review_rounds INT NULL`（per-task 轮数上限）。迁移在
  `engine._ensure_dynamic_table_indexes`（ALTER ADD COLUMN，幂等；仅对当前 session 已
  存在的老表跑，新建表跳过——见 F_83 § 后续修复）。
- **`team_info` 新列**：`dispatch_mode TEXT NOT NULL DEFAULT 'autonomous'` 与
  `enable_task_verification BOOLEAN NOT NULL DEFAULT 0`——build_team 选定的**实例级生效值**，
  冷恢复回填 `TeamBackend`。静态表迁移 `engine._ensure_team_info_capability_columns`。
- **spec 配置**（`TeamAgentSpec`，仅 leader 侧消费）：`verify_vote_threshold: float = 2/3`
  （(0,1]）、`default_max_review_rounds: int = 3`（≥1）、`review_stall_timeout: int = 1800`
  （秒，>0）、`enable_task_verification: bool = False`（提示词开关）；`dispatch_mode` 语义
  升级为能力上限。校验在 `_validate_review_settings`。
- **`enable_member_messaging: bool = False`**（F_126，`TeamAgentSpec` 静态开关，无 `build_team`
  覆盖、不落 `team_info`）：scheduled 成员是否可直接互发消息。`TeamSpec` 与
  `TeamJoinDescriptor` 各有同名镜像字段，供外部 CLI 成员的提示词与工具装配读取；autonomous 下忽略。
- **`max_subtask_depth: int = 0`**（F_128，`TeamAgentSpec` 静态开关，无 `build_team` 覆盖、不落 `team_info`）：
  scheduled 成员能否拆子任务、以及子任务最多嵌套几层（字段约束 `Field(ge=0)` 拒绝负数；0 = 关闭）。
  `TeamSpec` 与 `TeamJoinDescriptor` 各有同名镜像字段，理由同 `enable_member_messaging`；autonomous 下忽略。
- **新事件** `TASK_REVIEW_VOTE`（`TaskReviewVoteEvent`）：`member_name`=author、`reviewer`=
  投票人、`decision`、`review_round`、`pass_count`/`fail_count`/`reviewer_count` 票数快照。

### 自主停滞阈值（F_65）

- **spec 配置**（`TeamAgentSpec`，仅自主模式消费，调度模式忽略）：
  `stale_claim_idle_timeout: int = 600`（秒，>0——成员 idle 超此值且名下有该推的任务即自催，
  连续 3 个窗口无效则由该成员自报 leader。"该推的任务" = 持有的 `{PLANNING, IN_PROGRESS}`，
  一个活跃任务都没有时回落到名下最早的一个 `PENDING(assignee=self)`，见 F_69）、
  `stale_pending_idle_timeout: int = 600`（秒，>0——leader idle 超此值、且存在无 assignee
  的 `PENDING`、且 roster 里有非 leader 成员 READY，三者同时成立才自催）。
  校验在独立的 `_validate_stall_settings`（与 `_validate_review_settings` 分开：前者管停滞
  窗口，后者管验证闸旋钮）。
- **无新表 / 无新列**：停滞计时刻意**不落库**。它是运行时内存态
  `TeamAgentState.idle_since`（`time.monotonic()`，进程本地、不持久化）——持久时间戳
  （`task.updated_at`）在 pause 期间冻结而墙钟继续走，用它度量停滞必然在
  pause→resume 后报出假停滞。理由与不变量见 `S_03` 不变量 20 与
  `F_65_runtime-idle-clock-stall-nudge.md`。

### steering 消费配额（F_78）

- **spec 配置**（`TeamAgentSpec`，仅非 leader 成员消费）：`steer_batch_size: int = 2`
  （条，>0——一次模型调用最多吸收几条排队的 steering 输入，取不走的原封留在队列里由后续模型
  调用取走）。校验在独立的 `_validate_steer_batch_size`。`0` 被拒而不是当作"不限"：运行时
  的 `drain_steering` 保证队列非空时至少取 1 条，配 `0` 会**悄悄变成 1**，比直接报错难查。
- **无新表 / 无新列**：队列是进程内 `asyncio.Queue`（`LoopQueues.steering`），配额只影响
  每次取多少，不改变任何持久化状态。leader 不受此配额约束，理由见 `S_09` 不变量 29。

### 消息投递载荷 `meta`（F_63）

消息表 `TeamMessageBase` 新列 **`meta TEXT NULL`**（JSON 对象），承载框架模板消息的
**投递载荷**。迁移 `engine._ensure_message_meta_column`（ALTER ADD COLUMN，幂等；旧行读
NULL = 普通消息，行为不变）。

形状：`{"template": <prompts/<lang>/<key>.md 基名>, "refs": {"task": id, "member": name},
"params": {<标量>}}`。

三条铁律（防 meta 腐化成垃圾抽屉）：

1. **meta 是模板消息的单一事实**：该行 `content` 恒为空串，系统中不存在需要与 meta 保持
   一致的第二份表述。展开失败时投递点**从 meta 现场合成** fallback 行（模板 key + task_id），
   不预存副本。推论：**所有消息消费路径必须容忍「content 空 + meta 在」的行**——不得有
   `if not content: skip` 式防御。
2. **framework-only 投递载荷**：meta 只决定"这条消息如何被渲染/投递"，永不承载业务事实
   （任务真相在任务表、票在票表）。`send_message` 工具面不暴露 meta，只有框架（调度器交接）
   写它。凡是表能答的走 `refs` 投递时现查，`params` 只放表答不出的瞬时值（如某轮 fail
   feedback 聚合、解析后的轮数上限）。
3. **与 `protocol` 正交**：`protocol="json"` 维持"机器旁路控制报文"语义（tool approval
   fallback，绕过 LLM 渲染直喂中断恢复）；模板消息是普通 `"plain"` 的 LLM 正文。

占位符与命名空间白名单见 `S_22`「消息面」段与 `message_template.py`。

### Session checkpoint per-team namespace

session checkpoint 全局状态根的 `teams` 桶字段形状：

```python
state["teams"][team_name] = {
    "spec": ...,                  # TeamAgentSpec.model_dump()
    "context": ...,               # TeamRuntimeContext.model_dump()
    "model_allocator_state": ...  # allocator 的 round-robin 游标 / 已分配 model_id 等
    "lifecycle": ...,             # TeamLifecycle 字符串
    "checkpoints": ...,           # {name: {count, description, created_by}} 命名 fork 快照
}
```

读写入口（`runtime/metadata.py`）：

| 函数 | 语义 |
|---|---|
| `read_team_namespace(session, team_name)` | 取桶；缺失返回 `None` |
| `write_team_namespace(session, team_name, payload)` | 整体覆盖该 team 的桶 |
| `merge_team_namespace(session, team_name, partial)` | 浅合并；`partial` 中的 key 只覆盖同名 key，不动其它 |
| `remove_team_namespace(session, team_name)` | 删除桶；返回是否真删了 |

**禁止**直接在 root 上 `update_state({"spec": ...})`（见 I-16）。

### `TeamLifecycle` × `RuntimeState` 矩阵

两枚举不互转，但语义上有交集 —— 同一 team 在 spec 与 pool 两层各取一个值：

| `TeamLifecycle` | `RuntimeState` | 含义 |
|---|---|---|
| TEMPORARY | RUNNING | 一次性团队，正常执行中 |
| TEMPORARY | PAUSED | 一次性团队，已 pause（可 resume，pool 仍持有） |
| PERSISTENT | RUNNING | 持久化团队，当前 round 在跑 |
| PERSISTENT | PAUSED | 持久化团队，跨 round 间 standby |

`TeamLifecycle` 进 spec → 跨进程序列化；`RuntimeState` 留在 pool entry，进程内
in-memory，不写 spec。

## Meeting text storage

On MySQL and MariaDB, new per-session meeting tables store `addressed_members` as
`LONGTEXT NOT NULL`. New per-session speech request tables store nullable
`content` as `LONGTEXT` and `speech_text`, `mentions`, and `routing` as
`LONGTEXT NOT NULL`. Other database backends use `TEXT` for these fields.

See [the MySQL and MariaDB meeting storage fix](../../bugfix/agent_teams/B_20261211_1651_meeting-mysql-longtext.md).

## Meeting publication identifiers

The host decides which outbound messages enter the meeting queue and enqueues
them before sending. A meeting lease governs explicitly queued requests.
Ordinary Team sends follow their existing delivery contract, and the host
supplies the speech text and acknowledges playback.

`MeetingRoute` accepts recipient names in a tuple or list and stores them as
a tuple in the original order. Other container types raise `TypeError`
during route construction.

`SpeechRequest` in `schema/meeting.py` distinguishes reserved publication IDs
from published source references:

- `publication_message_ids: tuple[str, ...]` is derived from the existing request
  identity and route for requests containing text. It is available on enqueue,
  claim, inspection, and reconstruction. Multicast uses a distinct ID for each
  recipient in route order. Direct, broadcast, and group-chat routes each
  reserve one ID.
- Reserving an ID creates no Team message. The host supplies the reserved IDs to
  the normal Team message sender and then records the resulting messages through
  `MeetingCoordinator.finish_publication()`.
- `source_message_ids` stays empty until publication is recorded. A reserved ID
  alone cannot finish publication or acknowledge playback of unpublished text.
- `finish_publication()` records source IDs only for the current lease and
  request owner. A revoked lease or closed meeting leaves the request's source
  references and queued text intact.
- Speech-only requests expose no publication IDs. The member-facing speaker view
  redacts reserved IDs together with source references and text.
- The field is appended with an empty-tuple default to preserve existing
  positional construction. It is a derived projection, not a database column.

Usage: [Meeting audio queue](../../../../docs/dev/meeting_audio_queue.md).
Implementation and validation: [F_20261106_1222_meeting-audio-queue](../../feature-impl/F_20261106_1222_meeting-audio-queue.md).
## Goal 模式配置

```python
class TeamGoalSpec(BaseModel):
    strategy: Literal["agent_report", "transcript", "hybrid"] = "hybrid"
    max_attempts: int | None = 10     # ge=1；None = 不限
    token_budget: int | None = None   # ge=1

LeaderSpec.goal: TeamGoalSpec | None = None
TeamAgentSpec.member_goal: TeamGoalSpec | None = None
TeamMemberSpec.goal: bool | None = None          # 预定义成员；None = 跟随 member_goal
TeamMemberOptions.goal: bool | None = None       # 落库的成员级开关
TeamRuntimeContext.goal_enabled: bool | None     # 由 options.goal 带入成员装配
```

- 全部默认关闭。生效规则由 `agent_teams/goal.py::resolve_goal_spec` 唯一定义：leader 取
  `leader.goal`；角色为 `TEAMMATE` 且 `goal_enabled is not False` 的成员取 `member_goal`；其余角色、
  以及任何带 `cli_agent` 的成员一律无 goal。
- `leader.goal` 与 `leader.cli_agent` 同时配置在 spec 校验期被拒。
- `TeamMemberOptions` 是 JSON blob，新增 `goal` 键不需要 DB 迁移。
- goal 自身的状态不在 team DB：`GoalRecord` 与成员 goal 绑定的任务 id（键 `team.goal.task_id`）都在
  成员自己的 session state。

## 与其它 spec 的关系

- **`S_01_public-api-and-spec-flow.md`**：本规约钉死 schema 形状，S_01 描述
  这些 Spec 如何流经 `TeamAgentSpec.build()` 与 `Runner.run_agent_team*`。
  schema 是数据，S_01 是控制流。
- **`S_02_team-agent-architecture.md`**：`TeamRuntimeContext` 是
  `TeamAgent.configure(spec, context)` 的入参之一，S_02 钉死 TeamAgent 内部
  四象限分解，本规约提供它消费的字段形状。
- **`S_03_coordination-protocol.md`**：消费 `TeamEvent` / `EventMessage` /
  `TeamTopic`；本规约钉死事件 schema，S_03 钉死 trigger 规则与 handler 路由。
- **`S_04_session-and-recovery.md`**：消费 per-team namespace
  字段（`spec` / `context` / `model_allocator_state` / `lifecycle`）；本规约
  钉死 namespace 形状，S_04 钉死何时读 / 写 / 合并、bind / release 状态机。
- **`S_05_member-spawn-and-stream.md`**：消费 `MemberStatus` / `ExecutionStatus`
  状态机与 `TeamOutputSchema` 升级路径；本规约钉死状态枚举与 stream 字段，
  S_05 钉死状态转移触发点与 stream observer 注册时机。
- **`S_06_runtime-pool-dispatch.md`**：消费 `TeamLifecycle`（spec 字段）与
  `RuntimeState`（pool 字段）的边界（见 I-12）；本规约钉死两枚举的归属，
  S_06 钉死 7 路 dispatch truth table 与 finalize 决策。
- **`S_07_interaction-views-and-hitt.md`**：消费 `TeamRole.HUMAN_AGENT` 与
  `enable_hitt`；本规约钉死字段语义与一致性约束（I-6 / I-7），S_07 钉死
  HITT runtime 表面与三视角交互模型。
- **`S_08_team-tools-contract.md`**：消费 `TaskSummary` / `TaskDetail` /
  `TaskListResult` / `MemberOpResult` / `TaskOpResult` / `TaskCreateResult` /
  `GraphMutationResult`；本规约钉死返回模型与写路径结果包装的形状，S_08
  钉死团队工具的描述契约与 ID 命名。


## 会话执行设置（F_20261104_1721_session-execution-settings）

静态表 `team_session_settings`：`session_id` 主键、`settings_json` JSON 文本、`version` 整数。
设置独立于团队行与成员行，首轮 leader 执行工具前即可创建。`SessionSettingsDao.initialize`
不覆盖已有行；`replace(..., expected_version=...)` 采用 CAS 并递增版本；`get` 返回已提交值。
表由静态 schema 初始化创建，已有数据库无需修改旧表。全量 runtime-state 清理包含此表。
暂停、成员重建和 session 动态表释放不删除设置。平台负责 settings JSON 的校验与策略解释。
