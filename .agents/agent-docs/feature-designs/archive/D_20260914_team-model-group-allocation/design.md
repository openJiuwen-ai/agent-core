---
id: D-20261107-1635-team-model-group
title: Team 模式模型组接入与成员模型分配
slug: team-model-group
status: shipped
stage: archive
reviewers: []
created: 2026-09-14
updated: '2026-09-14'
version: 1
domain: core
modules:
- agent-teams
legacy_module_refs:
- agent_teams
- agent-teams
- jiuwenswarm/team-agent
tags: [agent-team, model-group, intelli-router, model-pool, external-cli, recovery]
related: []
author: '@<huanghao>'
author_note: 由历史 owner 字段原值迁移
type: D
files: []
legacy_id: SDD-0019
legacy_path: .agents/agent-docs/feature-designs/proposals/SDD-0019-team-model-group/design.md
renamed_at: '2026-11-07T16:35:37+08:00'
id_time_basis: normalization
legacy_modules: [agent-teams]
module_note: Agent Teams 负责成员模型分配、模型池和恢复契约。Swarm Team Agent 负责持久化模型选择、调用编译入口和装配 TeamSpec。
path_topic: team-model-group-allocation
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-09-14'
  basis: 本会话用户确认按 agent-core 已实现范围校准并归档；宿主选择持久化、重编译和真实联调待核实。归档日期仅记录管理操作，不补录历史审批或验收；完整原稿、历史元数据和验证记录保留。
path_date: "2026-09-14"
path_date_note: "原稿 .agents/agent-docs/designs/proposals/SDD-0019-team-model-group/design.md（Git blob d6567ef1efe298bf6af68c7d9b8e6fbdd73a7149）的 created。"
---

# Team 模式模型组接入与成员模型分配

## 1. 背景与问题 (Why)

模型组将业务选择、成员分配和请求级路由分开：宿主保存稳定选择，compiler 生成配置，Team 分配逻辑模型，Foundation IntelliRouter 选择实际 deployment。原稿描述的 Core 装配断点已有实现；本文按当前 Core 边界校准，宿主集成是否完成另行核实。

完整校准前原稿（含原 frontmatter、示意代码、待实现清单、评审和验证记录）保存在[历史原稿](assets/model-group-design-history.md)。原稿仅作历史依据；本文不以原稿中的“待评审”或历史 F 的测试数量推断本次审批、验收或宿主交付。

### 1.1 当前链路

当前 Core 消费链路为：

```text
宿主选择与编译（本轮未核实宿主实现）
    -> materialize_model_group(compiled, selection=None)
    -> 单一 "*" ModelPoolEntry + intelli_router strategy
    -> build_model_allocator() / IntelliRouterAllocator
    -> 普通成员逻辑分配 / 外部 CLI 真实部署解析
    -> spawn_manager / TeamRuntimeContext / runtime
```

Core 实现入口见 [pool.py](../../../../../openjiuwen/agent_teams/models/pool.py)、[allocator.py](../../../../../openjiuwen/agent_teams/models/allocator.py)、[blueprint.py](../../../../../openjiuwen/agent_teams/schema/blueprint.py)、[spawn_manager.py](../../../../../openjiuwen/agent_teams/agent/spawn_manager.py)。历史 TeamManager 调用链保存在原稿，本轮不据此认定宿主当前仅支持普通池。

### 1.2 上游已交付的能力

Core 装配消费 compiler 的 `CompiledModelSelection`，其中包含 `selected_type/selected_id`、`model_client_config` 和 `model_request_config`。模型组客户端为结构化 `intelli_router`，包含非空 deployments；解析权限、密钥及合并请求参数属于上游编译责任。

Team 保留 deployment 顺序及结构化路由参数，不重新读取 catalog 或实现 Router。普通成员消费完整路由配置；CLI 连接配置只投影 `model/provider/api_base/api_key`，不等价于完整 deployment。

### 1.3 Team 当前的三个断点

本节标题保留历史锚点，原有三个断点的原句见历史原稿。当前 Core 已具备：

1. 结构化编译产物到单一 `*` 主池的物化入口；
2. 逻辑成员分配与请求级物理路由的分层；
3. 外部 CLI 的真实模型目录、名称解析与 provider 过滤。

尚不能由这些实现推断宿主已完成稳定选择持久化、重编译触发及真实联调，见 §6.2、§12.2。

### 1.4 方案边界

本 D 维护 agent-core 的模型组装配、分配、成员引用及恢复接线。宿主持久化 `ModelSelection(type, id)` 并准备当前配置；Foundation 维护请求级 route/retry/fallback；外部 CLI runtime 维护协议、认证失败识别和 fallback 执行。归档确认仅覆盖前述 Core 已实现范围。

## 2. 目标与非目标

已实现的 Core 范围：

- 将合法模型组编译结果物化为单一 `*` 条目，保留结构化 deployment 快照；
- 普通成员使用逻辑组或 `fallback_tag` 固定路由；外部 CLI 使用真实部署名称；
- 从当前池恢复轻量成员引用，兼容普通池名称/位置及 allocator 历史状态；
- 更新池前先构造、校验候选 allocator，再同步替换当前引用。

宿主稳定选择读写、选择失效处理、重新编译及真实端到端联调不在本次完成认定中。运行时 checkpoint 可能包含已解析凭证，不能取代业务选择存储；其保护责任沿用现有 checkpoint 管理。本 D 不保证所有设计指标已埋点，也不新增宿主事务、UI 或 SDK 行为。

## 3. 术语与上下文

| 术语 | 当前含义 |
|---|---|
| 业务选择 | 宿主负责的 `ModelSelection(type, id)` |
| 编译产物 | compiler 的客户端、请求配置及选择标识 |
| 主池 | `TeamSpec.model_pool`；模型组仅含一个逻辑 `*` 条目 |
| deployment | Router 中的真实模型、provider、地址、凭证与路由参数 |
| 普通成员坐标 | `model_name="*"`、`model_index=0`，可选 `route_tag` |
| CLI 成员坐标 | 真实模型名称及现有位置字段，active/fallback 引用分别保存 |
| CLI 投影 | 从真实 deployment 生成连接配置，不建立第二个池或 allocator |
| 旧坐标 | 普通池已有的名称和同名组内位置，按现有规则读取 |

### 3.1 两级路由的职责边界

| 层 | 负责 | 不负责 |
|---|---|---|
| 宿主 | 稳定业务选择、解析编译触发、Team 配置装配 | Team 内部 allocator 与 Router 算法 |
| compiler / Foundation | 配置编译、请求级路由和可靠性 | Team 成员名册与数据库引用 |
| Team allocator | 逻辑分配、route_tag、真实 CLI 部署目录 | 物理请求重试、认证失败判定 |
| Team 恢复与启动 | 按当前池解析引用，装配成员运行配置 | 重新解析业务选择权限及密钥目录 |
| CLI runtime | 独立 CLI 请求、协议和支持范围内的认证 fallback | IntelliRouter 的请求级路由 |

### 3.2 上下游交接条件

`materialize_model_group(compiled, selection=None)` 接受编译结果；提供 selection 时校验类型与 ID 一致，不提供时仍校验编译类型为模型组、client provider 为 `intelli_router` 且 deployments 非空。Team 不据此证明上游权限检查已执行。

宿主将返回的单条列表用于 Team 池并选择相符策略。普通模型与 convenience `model_intelli_router` 蓝图入口继续按现有分支装配；Core 接收配置不代表宿主已完成双路径接入。

## 4. 方案设计 (What / How)

### 4.1 总体架构

```text
宿主稳定选择 -> compiler -> 单一 "*" 主池 -> IntelliRouterAllocator
                                           ├─ 普通成员 -> Router
                                           └─ CLI 部署解析 -> 独立 CLI runtime
```

主池与 CLI 共用同一份结构化部署来源；CLI catalog 是查询结果，不是独立的持久化池。

### 4.2 数据流与时序

#### 4.2.1 Team 启动：选择模型组并包含 external CLI

宿主提供已编译配置，Core 物化主池、构造 allocator 并完成 Leader/成员分配。`TeamAgentSpec.external_cli_agents` 声明可使用的外部 CLI；对外工具入口为 `spawn_teammate(cli_agent=...)`。原稿中的 `spawn_external_cli` / `SpawnExternalCliTool` 是历史工具名称，backend 内部的 `spawn_external_cli_agent()` 仍是注册接口。

#### 4.2.2 普通成员请求

`allocate(None | "" | "*")` 返回唯一逻辑条目。显式名称必须匹配可选 `fallback_tag`，匹配忽略大小写并保存规范拼写；返回的 `Allocation.route_tag` 在物化成员配置时应用 `tag-filtered`，不修改共享池。未知 tag 返回 None，新建成员不得静默回退到全组。实际 deployment 由 Router 选择。

#### 4.2.3 external CLI spawn

1. 工具校验 CLI 已声明，按其 provider 能力和 provider predicate 生成合法候选。
2. 显式 active 名称在模型组 catalog 中精确匹配；禁止 `*`。查询失败时在成员登记前报错。
3. 缺省 active 不生成池 active allocation，沿用 CLI 静态配置或原生登录；显式 builtin model 按现有互斥和优先级处理。
4. fallback 的省略、null、空白表示未指定。不支持认证 fallback 的 provider 拒绝非空 fallback；支持认证 fallback 且存在兼容候选时要求明确填写合法名称，不自动补齐。
5. 模型组没有可供“当前物理模型优先”使用的逻辑 `*`；普通池仍保留其当前模型优先规则。
6. 登记保存轻量 active/fallback 引用，启动时从当前池解析，再由 CLI runtime 处理认证及 fallback。Router 路由失败不触发 CLI 认证 fallback。

代码依据为 [tool_member.py](../../../../../openjiuwen/agent_teams/tools/tool_member.py) 的 `ExternalCliModelRules.resolve()` 和 [backends.py](../../../../../openjiuwen/agent_teams/external/cli_agent/backends.py) 的能力判断。

#### 4.2.4 冷启动恢复与主池更新

宿主是否在冷恢复前按业务 ID 重新编译属于待核实事项。Core 的恢复以已经提供的当前 Team 池为输入：

- 普通模型组成员统一解析逻辑 `*`、位置 0 和保存的 route_tag；旧普通池物理名称不会被误用于 CLI 部署恢复。保存的 tag 不再可选时，恢复记录警告并退回组级路由，这与新建时拒绝未知 tag 不同。
- 外部 CLI 的 active 和 fallback 模型引用均可从成员记录恢复；对保存的非 `*` 真实模型名，按 cli_agent 过滤当前 catalog，取第一个同名兼容部署。名称不存在或不兼容时明确失败，不能静默替换为组默认部署。
- 无池 active 引用时继续静态配置/原生 CLI 路径。普通池的旧名称缺失会先尝试池首项兼容回退，不能将模型组真实名称的拒绝规则泛化到普通池。历史 CLI `*` 引用不会进入真实名称 resolver，而是继续配置转换/协商路径；新建工具已拒绝此输入，不能据此声称所有历史异常引用均在 resolver 阶段拒绝。

`AgentConfigurator.update_model_pool(new_pool)` 先继承池 ID、构造 candidate_spec 和新 allocator；成功后同步替换 spec 的池、configurator allocator 和 backend allocator。没有自动改写 strategy、重编译业务选择、跨存储事务或显式互斥区承诺；策略切换与宿主并发协调需由调用方处理。已物化的活动配置不被此方法强制重建。

### 4.3 接口与数据模型

#### 4.3.1 接口契约（Requirement / Scenario）

| # | 当前契约 | 责任边界 |
|---|---|---|
| R1 | 合法编译产物生成单一结构化 `*` 主池 | Core 物化 |
| R2 | 普通成员分配逻辑组或可选 tag | Router 决定实际部署 |
| R3 | CLI 用真实名称查询并过滤实际 provider | 工具定义兼容 predicate |
| R4 | 缺省 active 不隐式填写 `*` | 静态配置、builtin 及 CLI 原生语义保留 |
| R5 | fallback 按 provider 能力和候选集合校验 | runtime 执行认证 fallback |
| R6 | 成员保存轻量 active/fallback 引用 | runtime 快照与业务选择分开 |
| R7 | 宿主稳定选择和重编译 | 本轮待核实 |
| R8 | 候选 allocator 构造失败前不修改当前引用 | 不宣称跨存储原子提交 |
| R9 | CLI 请求不经过 IntelliRouter | 独立 CLI 观测边界 |

#### 4.3.2 compiler 产物到 Team 主池的映射

实际公开入口为 [materialize_model_group](../../../../../openjiuwen/agent_teams/models/pool.py)：

```python
def materialize_model_group(compiled: Any, selection: Any | None = None) -> list[ModelPoolEntry]: ...
```

返回列表恰有一个 `model_name="*"`、`api_provider="intelli_router"` 的条目，顶层 key/base 为空；完整 Router 配置进入 `metadata.client.intelli_router`，可选 verify_ssl 进入 client metadata。请求配置按 JSON、exclude_unset、exclude_none、by_alias 序列化，剔除 model/model_name，保留显式非模型参数；部署级默认参数仍归 compiler/Router。

没有 `team_request_overrides` 参数，也没有文中旧示意的 `to_model_group_pool_entry()` API。结构化配置随 checkpoint 保存时可能包含凭证，不能当成业务选择或共享配置表。

#### 4.3.3 allocator 接口

现行接口见 [allocator.py](../../../../../openjiuwen/agent_teams/models/allocator.py)：

```python
@dataclass(frozen=True, slots=True)
class CliModelAllocation:
    model: str
    provider: str
    api_base: str
    api_key: str
    route_id: str | None = None

class IntelliRouterAllocator:
    # provider_filter 由调用方提供，CLI 查询将其应用到实际 deployment.provider。
    def list_cli_models(self, provider_filter=None) -> list[CliModelAllocation]: ...
    def resolve_cli_models(self, model_name: str, provider_filter=None) -> list[CliModelAllocation]: ...
```

`IntelliRouterAllocator` 校验唯一星号池和非空合法 catalog，保存 deployment 副本。逻辑 allocate 不对顶层 intelli_router 应用 CLI provider filter；真实目录查询按声明顺序返回候选，真实名称精确匹配，空名和星号不能解析为 CLI 部署。

`CliModelAllocation` 可携带 route_id；其 `to_external_config()` 才投影为四字段连接配置，`to_team_model_config()` 用于启动上下文。普通成员的 `Allocation` 仍携带逻辑 entry、group_index 和可选 route_tag；CLI 通过 persistence_model_name 保存实际名称。模型组 state 只有 pool_digest，不维护轮转计数。

#### 4.3.3.1 CLI 临时配置的生命周期

当前链路是 `SpawnTeammateTool` / `ExternalCliModelRules` → `TeamBackend.spawn_external_cli_agent(allocation=..., fallback_allocation=...)` → 成员轻量引用 → `spawn_manager.build_context_from_db()` → `TeamRuntimeContext.member_model/fallback_member_model` → `external_cli_spawn.py`。

backend 注册接口不接收原稿拟议的 external_model_config/fallback_external_model_config 临时参数。启动链将上下文中的模型配置转换为 ExternalCliModelConfig；builtin_model 优先于池 active 和静态连接配置，provider 启动前继续执行现有端点/fallback 协商。

active/fallback 引用都可持久化并在恢复时解析；不能再写“fallback 仅由本次请求提供、绝不从成员数据恢复”。普通成员 options 的轻量引用不存 deployment 凭证，但运行时上下文和 checkpoint 可以包含配置，不能推广为“四字段始终不落盘”。

恢复出 fallback 配置不等于本次启动会启用它：provider 须满足 ModelConfigProvider、AUTH_FALLBACK 和 ENDPOINT_MODELS 能力；CLI 原生登录（含无端点的 builtin model）才保留认证 fallback，池 active 或静态 active 已使用自定义端点时，`_member_model_config()` 不向 provider 传入 fallback。这不会自动删除数据库中的 fallback_model_ref。

认证切换只由 `auth_required` 错误触发，并受未激活过 fallback、未请求 abort 等条件限制。provider 先尝试建立 fallback 连接，再通过交互请求确认；Team 成员路径绑定的回调调用 DAO，将 fallback_model_ref 复制为 active model_ref、清除 builtin_model，并保留 fallback_model_ref 和其他 options。持久化成功才返回 COMPLETED 并确认切换、重放当前 turn；回调返回 False 或抛错则 DECLINED，provider 尝试恢复主连接，保留原失败。通用 MemberRuntime 未绑定 promote 回调时可直接确认，不能将这种通用运行方式当作 Team 数据库写入成功证据。细节见 [CLI 装配](../../../../../openjiuwen/agent_teams/external/cli_agent/spawn.py)、[成员引用](../../../../../openjiuwen/agent_teams/tools/member_options.py)、[MemberRuntime](../../../../../openjiuwen/agent_teams/external/member_runtime.py) 和 [Provider fallback](../../../../../openjiuwen/harness_providers/base.py)。

#### 4.3.4 Team persistence 与成员数据

宿主的稳定业务选择示例为 `{"type":"model_group","id":"mg_general"}`。原稿 get/set_team_selection 是宿主接口设想，不是本轮确认存在的 Core API。

Core `Allocation.to_db_ref()` 的普通模型组引用示例：

```json
{"model_name": "*", "model_index": 0, "route_tag": "primary"}
```

未固定路由时不保存 route_tag。CLI 使用真实模型名；fallback_allocation 同样生成独立 fallback_model_ref。Core 按当前池恢复引用，不在恢复路径调用业务 catalog 或 compiler。

普通池 `resolve_member_model()` 先按名称找到组，再按有效位置读取；位置无效时取同名组第一个，名称不存在时返回 None，由调用方处理既有回退。不能将其写成强制唯一名称匹配，也不能对普通成员套用 CLI 的精确物理名称规则。

#### 4.3.5 callback 与生命周期

工具/rail 可以持有稳定的 `backend.allocate_model` bound method；backend 内部每次分配使用当前 `_model_allocator`，CLI list/resolve 也通过当前 allocator 的 catalog 能力调用。池更新时 `update_model_allocator()` 同步替换引用及兼容回调。

因此，不应规定“长期对象不得保存任何 bound method”，也不应描述为每次读取 configurator 的另一套代理实现。已分配配置不会因替换 allocator 自动变更；后续分配和恢复读取当前入口。

### 4.4 关键流程

#### 4.4.1 正常路径：模型组 + 普通成员 + external CLI

宿主提供编译产物 → Core 物化单星号池并构造 allocator → 普通成员取得逻辑配置 → 工具按 CLI 声明解析真实 active/fallback → backend 登记轻量引用 → spawn_manager 从当前池装配上下文 → 原生 Router 或独立 CLI runtime 执行。宿主起点的真实联调情况不由本链路代码推断。

#### 4.4.2 边界情况

| 情况 | 当前边界 |
|---|---|
| 非模型组编译类型、错误 provider、空部署 | 物化拒绝 |
| allocator 不是唯一合法星号池 | 构造拒绝 |
| 新建成员指定未知 tag | 拒绝分配 |
| 恢复时保存 tag 已失效 | 警告并回到组级路由 |
| CLI 星号、未知真实名称或无兼容候选 | 登记前拒绝；保存引用恢复失败时明确报错 |
| CLI fallback 省略 | 按 provider 能力及兼容集合决定是否允许 |
| 业务选择失效 | 宿主错误语义与恢复联调待核实 |
| 新池构造失败 | 当前池与 allocator 尚未被替换 |

### 4.5 配置与开关

Core 以实际池形态和策略装配模型组；compiler 入口要求合法结构化配置，蓝图的 model_intelli_router convenience 入口同样生成单一逻辑池。宿主选择类型、普通池来源互斥、更新触发和重新编译是宿主待核实责任。

#### 4.5.1 Team 模式矩阵与 external CLI 门控

| 池形态 | external_cli_agents | 消费方式 |
|---|---|---|
| 普通池 | 空 | 普通成员原有分配 |
| 普通池 | 非空 | 普通成员分配及原有 CLI 池选择 |
| 模型组 | 空 | 普通成员逻辑组/tag 分配 |
| 模型组 | 非空 | 普通成员分配及真实 CLI 部署目录/解析 |

external_cli_agents 是能力声明；allocator 自身总有 deployment catalog 查询能力。此处 CLI 投影视图是查询结果，当前没有 external_cli_model_pool 配置字段、第二个 allocator 或第二套 checkpoint state。

### 4.6 选择 → 池 → 消费者总览

宿主选择由业务 ID 表达；Core 模型组池由唯一逻辑星号表达；普通成员引用逻辑组及 tag；外部 CLI 引用实际模型名。四者不能互换。请求级实际模型观测见[模型组实际路由模型标识](../D_routed-model-identity/design.md)。

## 5. 关键决策与权衡 (ADR)

### 5.1 ADR-1：compiler 模型组压成一个主池 entry

保留完整 deployments，避免在 Team 和 Router 两层重复选择 endpoint；不同真实模型名不展开为多个 Team 池条目。

### 5.2 ADR-2：模型组使用 IntelliRouterAllocator

普通池策略继续使用既有 allocator；模型组 allocator 负责逻辑分配和真实 catalog 查询，不实现 Router 算法。

### 5.3 ADR-3：active/fallback 名称显式传递

CLI 显式选择使用实际模型名；缺省 active 不补星号；fallback 以 provider 能力和候选集合为条件校验，后续认证处理仍属于 runtime。

### 5.4 ADR-4：请求级可靠性只由 Foundation 负责

普通模型组成员的路由可靠性由 Foundation 处理；独立 CLI runtime 有自己的 SDK、认证及生命周期规则，两条请求链不混用。

### 5.5 ADR-5：业务 ID 与 runtime snapshot 分离

业务稳定选择属于宿主；Core 配置与 checkpoint 是运行时快照，可能包含已解析凭证，不能替代业务持久化。

### 5.6 ADR-6：新模型池成员按名称恢复，旧成员按兼容路径恢复

普通模型组成员按逻辑星号和可选 tag 恢复，CLI 按实际名称恢复；普通池沿用名称/位置及位置失效时的同名首项兼容。

### 5.7 ADR-7：结构化 compiler 产物是唯一新写入格式

compiler 驱动入口只消费结构化 intelli_router 产物；convenience 蓝图仍是现有配置入口。早期多条目布局保留于历史 F，不据此恢复写入旧布局。

### 5.8 ADR-8：先构建后提交

先完成候选池和 allocator 的构造校验，再同步替换当前引用。此取舍不提供跨数据库事务、自动策略迁移或活动客户端热切换承诺。

## 6. 影响面与兼容性

### 6.1 agent-core 影响面

| 实现 | 职责 |
|---|---|
| models/pool.py、schema/blueprint.py | 结构化物化与蓝图池装配 |
| models/allocator.py | 分配、route_tag、CLI catalog、历史状态兼容 |
| tools/tool_member.py、tools/team.py | CLI 参数与能力校验、成员登记及当前 allocator 入口 |
| agent/agent_configurator.py | 候选池构造、allocator 替换 |
| agent/spawn_manager.py | 当前池引用解析、成员模型上下文 |
| spawn/external_cli_spawn.py | CLI 配置转换、协商及 promote 接线 |
| agent/recovery_manager.py | allocator 与运行时恢复快照 |

### 6.2 JiuwenSwarm 影响面

以下均为宿主协作要求，本轮只调整 agent-core，未确认宿主当前完成度，也不将“未核实”等同于“未实现”：

- Team 维度保存和读取稳定 ModelSelection；处理缺失、禁用、权限变化和选择失效；
- 普通模型/模型组双路径编译装配，选择相符的池策略；
- 冷恢复和配置变更时重新解析编译，并将当前池交给 Core；
- 业务持久化、配置更新及恢复并发的协调和错误展示；
- 真实宿主、provider 凭证与 CLI 的集成/E2E。

宿主实现与验证证据由所属仓库维护；本 D 仅约定交接责任，不能以 Core 代码和测试代替宿主完成证据。

### 6.3 向后兼容

普通池策略、旧 TeamSpec、旧 checkpoint 和成员名称/位置引用沿用既有读取路径；模型组新建采用单星号布局。ByModelNameAllocator 列表计数和旧字典兼容由 F_16 记录；F_67 的多条目布局是历史方案，不是当前合法模型组布局。模型组普通成员的失效 tag 恢复与 CLI 保存名称不可用的失败语义应分别测试。

### 6.4 不兼容输入与错误语义

配置/allocator 形态错误在构造阶段拒绝；CLI 参数、能力或 provider 不兼容在登记前失败；保存的 CLI active/fallback 名称恢复失败明确报错。宿主选择失效的业务错误码和 UI 文案不由本 D 伪定。模型组 tag 恢复降级按 §4.2.4，不得泛化为 CLI 静默折回。

## 7. 测试与验证

本节定义验证范围并链接证据来源，不将设计条件逐项标记为已经验收。历史执行结果保存在 F，当前测试执行结果在本次交付说明中报告。

### 7.1 验收标准

| ID | 验证范围 | 证据/限制 |
|---|---|---|
| AC-1/2 | 单星号物化、JSON 快照、顺序与参数保留 | Core model_group_contract 测试 |
| AC-3 | 逻辑组/tag 分配与恢复 | route_tags、spawn_teammate_model_group 测试 |
| AC-4/5/7 | CLI 真实名称、provider 过滤及四字段投影 | catalog 契约与现有 CLI 测试；真实 SDK 联调另验 |
| AC-6 | 缺省 active、按能力校验 fallback | 工具代码与 CLI provider 测试，不推断全部真实认证路径 |
| AC-8 | active/fallback 引用与运行配置分离 | Allocation、spawn_manager 代码及恢复测试 |
| AC-9 | 宿主按业务选择重编译后恢复 | 宿主待核实 |
| AC-10 | 旧 allocator 状态及普通池兼容 | allocator、恢复相关单测和历史 F |
| AC-11 | 候选构造失败不替换、后续调用读取当前入口 | update_model_pool/backend 代码；不宣称全部并发事务已验证 |
| AC-12 | Router 与独立 CLI 观测边界 | 架构边界；真实采集接线另验 |
| AC-13 | 普通池/模型组及 CLI 声明组合 | 分支代码与相关工具测试；不据部分单测推断全部宿主组合 |

### 7.2 单元测试

相关现有测试：

- [test_model_group_contract.py](../../../../../tests/unit_tests/agent_teams/models/test_model_group_contract.py)：物化、catalog、过滤、快照隔离、非法形态及历史引用；
- [test_allocator.py](../../../../../tests/unit_tests/agent_teams/models/test_allocator.py)、[test_allocator_route_tags.py](../../../../../tests/unit_tests/agent_teams/models/test_allocator_route_tags.py)：策略、状态兼容与 tag；
- [test_spawn_teammate_model_group.py](../../../../../tests/unit_tests/agent_teams/tools/test_spawn_teammate_model_group.py)：工具选择、错误拒绝及恢复；
- [test_agent_configurator.py](../../../../../tests/unit_tests/agent_teams/agent/test_agent_configurator.py)、[test_recovery_manager.py](../../../../../tests/unit_tests/agent_teams/agent/test_recovery_manager.py)：现有装配与恢复回归；
- [test_external_cli_model_provider.py](../../../../../tests/unit_tests/agent_teams/external/test_external_cli_model_provider.py)：现有 CLI 模型/provider 约束。

- [test_member_options.py](../../../../../tests/unit_tests/agent_teams/test_member_options.py)：fallback 引用和 promote 后其他选项保留；
- [test_external_cli_spawn.py](../../../../../tests/unit_tests/agent_teams/external/test_external_cli_spawn.py)：原生/builtin 与自定义端点的 fallback 装配及能力协商；
- [test_member_runtime.py](../../../../../tests/unit_tests/agent_teams/external/test_member_runtime.py)：promote 成功、失败/异常和无回调时的确认边界；
- [test_base.py](../../../../../tests/unit_tests/harness_providers/test_base.py)：认证 fallback 确认后重放、拒绝后恢复主连接及切换异常处理。

这些是现有测试入口，不表示每项设计条件均有独立断言。

### 7.3 持久化与恢复测试

Core 检查当前池下逻辑星号/tag、CLI active/fallback 名称及普通池旧名称/位置的恢复；checkpoint 中 allocator 状态与配置快照不等于业务 ModelSelection 持久化。宿主选择读写、权限变化、冷恢复重编译、跨存储更新协调需补宿主证据，不能用 Core 单测替代。

### 7.4 集成 / E2E

F_67 保留其原基线的真实模型调用和历史通过记录；其临时团队验证及旧池形态不构成当前持久团队切换、宿主重编译或所有 CLI 认证降级路径的验收。本轮不改写历史结果，也不补造真实服务联调成功记录。

### 7.5 不属于 Team 的测试

Router 算法、provider SDK/协议、上游权限和密钥管理、宿主 UI，以及各端实际部署环境分别由所属模块验证。Core 单测通过不能替代这些验证。

## 8. 可观测性

原稿 §8 的日志字段表和指标名表保留在历史原稿中，属于设计预期；本轮未核实全部埋点，不将其计入 Core 已交付范围。

### 8.1 日志

现有恢复与 CLI 启动诊断以实现为准。不能因设计表列出字段便宣称已有统一日志事件；原稿的敏感字段保护要求仍适用，尤其不得新增凭证或完整 deployment 日志。

### 8.2 指标

team_model_group_assembly_total 等原拟指标不能直接视为已实现。普通成员 Router 事件与 CLI 独立请求的边界保留；具体观测接线见[模型组实际路由模型标识](../D_routed-model-identity/design.md)。

## 9. 风险与回滚

### 9.1 风险清单

主要风险是宿主未提供当前池、业务选择和快照混用、CLI 名称不可用、失效 route_tag、活动配置与新池并存，以及误将设计指标当作已有能力。原稿风险表完整保留于历史附件；其“动态读取 configurator”“互斥原子提交”等机制说明以 §4.2.4、§4.3.5 的现行边界校准。

### 9.2 回滚方案

回滚由宿主/运行时 owner 选择已验证版本或配置；不把部署展开为普通 Team 池，不将星号配置下发 CLI。池替换不会强制终止已有配置的活动请求；恢复和新建需要可解析的当前配置。跨存储回滚、版本兼容和真实环境观察仍需宿主证据，原稿回滚表不视为已实现自动化。

## 10. 开放问题 (Open Questions)

Core 的池形态、tag、CLI catalog 和更新入口已有实现。仍待核实的是 §6.2 的宿主选择持久化、重编译与并发协调，以及真实端到端、完整观测埋点。原稿已勾选的 OQ 属于当时的设计决定，不作为当前宿主实施证明。归档不关闭这些协作核实事项。

## 11. 评审记录 (Iteration Log)

| 轮次 | 日期 | 版本 | 评审人 | 结论 | 主要修改/讨论 |
|---|---|---:|---|---|---|
| 1 | 2026-09-12 | 1 | - | 待评审 | 基于上下游代码现状设计 Team 模型组装配，区分 compiler 产物、普通 Team 路径和本次待实现内容 |

上表按原稿保留。本会话用户确认按 Core 已实现范围校准并归档；归档管理日期见 frontmatter，不补录历史审批、评审人或验收日期。

## 12. 实现记录与偏差

历史实施、决策和实际验证仍归两份 F；本节仅校准设计边界和原待实现清单，未将本次检查结果冒充历史实施证据。

### 12.1 已存在的上下游能力

Core 已有 materialize_model_group、模型组 allocator/catalog、route_tag、当前池恢复与 allocator 更新；原稿中的旧工具名和拟议接线不代表仍待开发。Foundation/compiler 与 CLI provider/runtime 各自保留独立职责。

### 12.2 本文对应的 Team 待实现项

本节保留历史标题和锚点。原待实现清单已完整保存在历史原稿；现状应按下表读取：

| 原条目 | 校准后的状态 |
|---|---|
| JiuwenSwarm 稳定 ModelSelection 读写 | 宿主待核实，不能判断未实现 |
| compiler 到单一结构化星号条目 | Core 已实现 |
| CLI catalog、名称查询、过滤和四字段投影 | Core 已实现 |
| 成员坐标、旧 checkpoint 兼容和冷恢复 | Core 当前池解析已实现；宿主重编译另核实 |
| 动态 callback、pool update 原子替换 | Core 当前 allocator 入口和先构建后替换已实现；不承诺跨存储事务或自动策略切换 |
| TeamManager 普通/模型组双路径装配 | 宿主待核实 |
| §7 单元、集成、恢复和兼容性测试 | 有现有 Core 单测及历史 F 证据；宿主/E2E/完整观测不能视为全部验收 |

### 12.3 不计入 Team 实现

上游 catalog、权限、密钥解析与 compiler，Foundation Router 算法及其事件，外部 SDK/协议，以及宿主前端与业务选择存储，均不因本 D 归档而认定完成。其中 compiler/Foundation 可以位于同一仓库，但属于其他职责层，并非一概归为宿主。

### 实施归属补充

- [ByModelNameAllocator List Serialisation](../../../features/agent_teams/F_16_by-model-name-allocator-list-serialisation.md)：计数状态列表化、旧字典兼容及池摘要失配；不证明完整模型组宿主集成。
- [IntelliRouter Allocation Strategy](../../../features/agent_teams/F_67_intelli-router-allocation-strategy.md)：早期分配策略及其历史验证；多条目池形态和临时团队 E2E 保留原基线，不冒充当前单星号持久团队验收。

两份 F 的文件名、稳定 ID、单一 D 归属、历史正文和验证记录保持不变，仅随归档修复其 D 链接。完整校准前 D 原文见[历史原稿](assets/model-group-design-history.md)。

<a id="related-bugfix-records"></a>
## 相关修复记录

以下 B 仅关联各条列明的现有机制修复，独立于直接实施 F 清单；不改变 F/P 归属、设计生命周期或历史审批与验证结论。

- [同一模型选择被判成"换模型"，paused 团队每次追问都被拆掉重建](../../migration-references.md#ref-b7fdee18cf6b3aae)（B_20261107_1702_agent-teams-paused-team-rebuilt-on-every-request）：暂停实例使用当前模型池判断配置变化，以及恢复前的池身份继承。
