---
id: D-20261125-1052-team-reliability-harness-events
title: Team 可靠性检测器与成员 Harness 创建扩展事件
slug: team-reliability-harness-events
status: approved
stage: archive
author: zhanglongmin
author_email: zhanglongmin@huawei.com
reviewers: [zhanglongmin]
created: 2026-11-25
updated: 2026-11-25
approved-date: 2026-11-25
archived-date: 2026-11-25
domain: core
modules: [agent_teams]
tags: [team, extension, reliability, harness, events]
scope: agent_teams/extensions（新事件契约）、agent_teams/reliability（工厂接入）、agent_teams/external/cli_agent/spawn.py（harness 创建接入）、extensions/ops_build_handlers/team.py
related: [D-20261125-1951-team-extension-mechanism]
type: D
files: []
legacy_path: .agents/agent-docs/designs/archive/D-20261125-1052-team-reliability-harness-events/design.md
legacy_revision: ca2b95f6fc5c02a20d334d804071cdc5bc1d43b9
legacy_blob: 92411880c60e8606a269545f1a7911adcc364bac
---

# Team 可靠性检测器与成员 Harness 创建扩展事件设计方案

## 1. 设计定位与阅读说明

从 [D-20261125-1951-team-extension-mechanism](../D_20261125_1951_team-extension-mechanism/design.md) 拆出（母设计，其已落地部分由
[F_100](../../../feature-impl/F_20261024_team-extension-mechanism_team-extension-wiring.md) 实施归档），并按
2026-11 的代码现状校准接入点。本设计自包含：事件契约以本文为准，母设计正文作为历史方案
资产不再回改。实施归档将落在新的 feature 文档。

## 2. 背景、目标与范围

### 2.1 背景与问题

Team 扩展机制（`team.monitor_event` / `team.build_policy` / Ops 查询，见 F_100）已交付：插件可订阅团队事件、
改写协作规则、查询数据。成员构建链上剩两个不可定制的环节：

1. **可靠性检测器**：成员的 detectors 由静态 `DetectorsConfig` 配置驱动
   （`build_member_detectors`），插件无法追加或替换检测逻辑。
2. **成员 Harness 创建**：插件以扩展形式供给新 Agent 种类缺少声明式入口——
   进程级 provider 注册不经扩展框架的 Handler 生命周期管理（卸载 / 重载后名字
   残留），spec 声明的插件名字也无事件可挂、失败无从显式区分。

### 2.2 目标与关键场景

| 场景 / 触发条件 | 当前行为 | 目标行为 / 可观察变化 |
| --- | --- | --- |
| 宿主启用可靠性、插件注册 `team.build_reliability` Handler | 检测器固定由配置生成 | Handler 可在默认集合上追加 / 调整 / 短路替换检测器创建函数 |
| 插件查询 `ops.team.reliability_context()` | 不存在（namespace 无此方法） | 返回本次构建的只读可靠性配置快照 |
| 插件供给新 Agent（spec 声明、无已知后端） | 名字无法解析，成员创建失败 | 经 `team.create_harness` 由 Handler 供给未启动实例；无 Handler 明确失败；插件卸载后再建失败 |
| 宿主未接 bus / 未启用可靠性 | — | 两个事件的触发路径全部跳过，行为与不接扩展逐字一致 |

### 2.3 本次范围与非目标

- 本次包含：两个事件（`team.build_reliability` / `team.create_harness`）的输入输出模型、
  匹配规则、CORE 默认实现、宿主接线面，以及两处成员构建链的接入改造。
- 本次不包含：可靠性处置机制改造（Detector / RemediationPolicy / 上报链不动）；
  Harness provider SPI 的任何变化（不新增注册表）；Claude / Codex SDK 分支的创建
  接线（其启动参数全部静态声明于 spec，不经本事件，理由见决策 3）；**注册
  provider 成员的创建治理**（改写 config / 替换实例——provider 分支不经链、本地
  直构为唯一路径，需要时以加法接入并恢复 CORE creator 概念）。

## 3. 设计约束、假设与待决问题

- 已确认约束：事件注册 / 匹配 / 校验 / 容错沿用 `agent_teams/extensions/events.py` 的
  既有模式；`TeamReliabilityContext` 的绑定与 `ops.team.reliability_context()` 复刻 `policy_context` 模式（contextvar 快照 + 协议方法）。
- 已确认约束：Detector 保持同步纯逻辑契约（`observe(signal) -> Anomaly | None`），
  扩展链只产出**创建函数**而非实例——每个成员独立实例化，不共享有状态对象。
- 已确认约束：插件来源的 config = 通用键集（cwd / env / inherit_process_env /
  skills / skill_conflict，配置时含 cli_path / system_prompt_mode）；团队身份、
  宿主权限、会话、凭证及 checkpoint 不进入该映射。
- 关键假设：`build_cli_runtime` 是外部成员 harness 创建的收敛入口（团队成员 spawn /
  swarmflow worker / experts 拉起均经它）——已核对三个调用方，开发时再复核 experts 路径。
- 待决问题：无。

## 4. 方案设计

### 4.1 `team.build_reliability`：检测器创建函数集合

触发与链结构同 `team.build_policy`：成员可靠性组件构建或重建时触发一次；
复用缓存的 `reliability_components`（跨 rail 重建复用）不重复触发。

```mermaid
sequenceDiagram
    participant T as 成员构建（异步准备）
    participant B as EventBus
    participant H as 匹配的 Handler 链
    participant C as CORE
    T->>T: 绑定 team + reliability context 快照
    T->>B: trigger(team.build_reliability, session)
    B->>B: 按团队 / 成员 / 角色匹配
    B->>H: handler(event, ops, next)
    alt 继续默认构建
        H->>C: next_handler(event)
        C-->>H: 默认贡献集合（build_member_detectors 包装）
        H->>H: 追加 / 调整
    else 短路
        H->>H: 返回替代贡献集合
    end
    H-->>T: TeamReliabilityBuildOutput
    T->>T: 入口校验（类型 / name 唯一性 / create 契约）
    T->>T: 逐项 create(context) 实例化，其余装配照旧
```

**接入点（按现状校准）**——成员构建链（`TeamAgent.configure` →
`AgentConfigurator.setup_agent` → rail 元素工厂）整条是**同步**的，而事件链必须
await；两处消费点以惰性构建门统一处理：

| 消费点 | 形态 | 接入方式 |
| --- | --- | --- |
| `agent_configurator.setup_agent` | 同步 | bus 存在且可靠性启用时不构建 components，改为注入"构建计划"（build target + config 快照 + 工厂参数）到 extras 的复用槽 |
| `rails/elements.py` 的 `core.team.reliability` 工厂 | 同步（manifest 装配契约） | 构造 `PendingReliabilityRail`：首次 `before_invoke`（AgentRail 的 async 钩子，先于一切模型 / 工具信号）走链构建 components，并把结果写回 extras 复用槽——下一次 rail 重建的工厂直接复用（保持跨重建复用 detector windows 的现有语义）；无 bus 时保持现有同步构建 |

时序保证：`before_invoke` 在第一次 invoke 的最开端触发，先于
`before_model_call` 与工具信号——首个信号不会在 monitor 就绪前丢失。宿主未启用
可靠性（总开关关）时不触发事件——无扩展开销与既有事件的"无 bus 零变化"同语义。

### 4.2 `team.create_harness`：未启动成员 Harness 实例

**接入点（按现状校准）**：`build_cli_runtime` 按 `cli_agent` 名字四级解析——
claude / codex（SDK 分支）、adapter、已注册 provider、**spec 已声明但无已知后端的
插件名字**。前三类不经事件：SDK 分支本地全量直构（启动参数静态声明于 spec，不开
第二条部分配置通道）、adapter 无创建配置面、注册 provider 本地直构
（`resolve_provider().create` 为唯一路径，创建治理见非目标）。唯插件名字触发
`team.create_harness`：无默认 creator，Handler 必须供给未启动实例。名字解析注册表
优先于插件 Handler——插件使用命名空间名（如 `acme.my_agent`）；成员准入不再预拒
未知的已声明名字，失败移至创建期。

```mermaid
sequenceDiagram
    participant T as build_cli_runtime（插件来源）
    participant B as EventBus
    participant H as 匹配的 Handler 链
    participant C as CORE
    T->>T: 组装通用 config（cwd / env / skills / skill_conflict）
    T->>B: trigger(team.create_harness, session)——无绑定 creator
    B->>B: 按团队 / 成员 / provider 匹配
    alt Handler 供给
        H->>H: 返回未启动 harness 实例（须暴露 card）
    else 无 Handler
        H->>C: next_handler(event)
        C-->>T: 明确失败（无默认创建）
    end
    T->>T: 输出校验（类型 / 协议 / card）
    T->>T: ExternalHarnessMemberRuntime 装配链照旧（工具 / Policy / 启动 / 恢复）
```

- **config**：通用键集（cwd / env / inherit_process_env / skills /
  skill_conflict，配置时含 cli_path / system_prompt_mode）。`env` 只载宿主
  声明环境（join 描述符 + spec `extra_env` + home），不载继承的进程环境——
  进程内 handler 需要时可自读 `os.environ`，事件面不经此泄漏凭证。键集开放——
  链上 Handler 改值或加键都进 mapping，由供给 Handler 消费；无 model 键
  （无 provider 可映射，spec 模型池不自动映射，插件自管模型）。
- **供给契约**：Handler 必须返回未启动实例，实例须暴露 `card`（装配链挂载团队
  MCP 前检查 `harness.card.supports(MCP_TOOLS)`）；未接扩展总线的宿主上创建明确
  失败（不静默回退）；链尾（CORE）即"无供给"的显式失败——插件卸载后 Handler 随包
  回滚，下一次创建同样失败。卸载不影响存量成员：已创建成员持有 harness 实例、
  stdio MCP 子进程与 checkpoint（均为 runtime 级），后续轮次不回插件解析、继续
  运行；任何重建路径（冷恢复 / ERROR 恢复 / DORMANT 唤醒）重跑解析链、同样明确
  失败——成员进 ERROR、leader 收到失败通知，团队继续。治理 Handler 对无供给的
  成员做 pass-through 会落到 CORE 失败——显式失败，属误配置场景。
- 恢复路径：实例读 checkpoint 与 Policy 投递基线的逻辑归
  `ExternalHarnessMemberRuntime` 现状，本事件不介入。

### 4.3 Pattern 匹配

- `team.build_reliability`：`role` / `team_name` / `member_name`（同 `team.build_policy` 的三字段）。
- `team.create_harness`：`provider` / `team_name` / `member_name`。
- 组合语义（AND / 精确值 / 缺失成员不匹配）沿用既有匹配规则，无新增。

## 5. 接口与数据模型

```python
@dataclass(frozen=True, slots=True)
class TeamReliabilityBuildInput:
    team_name: str
    role: TeamRole
    member_name: str | None

@dataclass(frozen=True, slots=True)
class TeamReliabilityFactoryContribution:
    name: str                      # 插件命名空间前缀，集合内唯一
    create: Callable[[TeamDetectorContext], Detector]

@dataclass(frozen=True, slots=True)
class TeamDetectorContext:
    member_name: str
    signal_kinds: frozenset[SignalKind]   # 当前路径实际支持的信号，不合成假定

@dataclass(frozen=True, slots=True)
class TeamReliabilityBuildOutput:
    factories: tuple[TeamReliabilityFactoryContribution, ...]

@dataclass(frozen=True, slots=True)
class TeamHarnessCreateInput:
    team_name: str
    member_name: str | None
    provider: str                         # spec 声明的插件 Agent 名（事件仅插件来源触发）
    config: dict[str, Any]                # 通用创建键集（开放）

@dataclass(frozen=True, slots=True)
class TeamHarnessCreateOutput:
    harness: HarnessProtocol              # 未启动实例
```

`TeamReliabilityContext`（实际生效配置快照，frozen）与
`ops.team.reliability_context()` 同 `TeamPolicyContext` / `policy_context` 形态；
字段集从 `ReliabilityConfig` 提取开发时定稿。

## 6. 关键决策与权衡

1. **检测器传创建函数而非实例**：每个成员独立实例化（Detector 有状态），集合可
   追加 / 去重（name 唯一性）；实例化时机留在 Team 校验之后，失败即成员准备失败，
   不静默回退（同 policy 构建的失败语义）。
2. **可靠性接入用惰性门**：elements 的 rail 工厂是同步 manifest 契约，不能等待事件；
   `TeamPolicyRail` 已验证"构造期存快照 + 首次模型调用异步构建"模式，复刻而非
   新造。
3. **`team.create_harness` 仅覆盖插件来源**：成员创建按名字四级解析（SDK →
   adapter → 注册 provider → 插件），唯插件名字触发事件——注册 provider 本地直构
   为唯一路径（其创建治理见非目标，需要时以加法接入并恢复 CORE creator 概念），
   事件保持单一职责：供给。Claude / Codex SDK 分支不经事件：其启动参数全部静态
   声明于 spec，为它们开插件改写通道会形成第二条部分配置面，且链产物替换本地
   全量构造将静默丢失 ssh / 模型 / skills 等静态声明参数——调整它们的创建配置
   应扩 spec 字段而非事件。
4. **开放键集**：插件来源 config 为通用键集，链上改值 / 加键都进 mapping，由
   供给 Handler 消费；入口不做键级白名单。
5. **内建名遮蔽**：工厂函数命名避开内建名（`list` 遮蔽教训，F_100）。
6. **不拆"Provider 解析"事件**：保留 provider 体系（注册表仍供 pip 包自激活）与
   要求新 Agent 先解析成 provider 是两个要求——后者只有需要在创建前取得 provider
   能力声明与配置映射时才成立。当前目标（插件供给自己的 Agent）用实例供给即足；
   将来真需要时以**加法**在解析梯上加一级，不破坏既有 Handler 契约。

## 7. 验收场景（定义预期，执行归开发记录）

| ID | 场景 | 预期 |
| --- | --- | --- |
| R-V1 | 宿主启用可靠性 + 无插件 | 检测器集合与纯配置驱动逐字一致 |
| R-V2 | 插件追加检测器贡献 | 成员的 monitor 消费到追加的 Detector |
| R-V3 | 插件短路替换集合 | 默认集合不构建，替代集合生效 |
| R-V4 | `ops.team.reliability_context()` | CORE 与 Handler 读到同一快照；链外调用报错 |
| R-V5 | 宿主未启用可靠性 | 事件不触发，零开销 |
| R-V6 | 惰性门（elements 路径） | rail 构造期不等待事件；首次 `before_invoke` 前完成构建 |
| R-V7 | Handler 抛错 | 框架隔离跳过、链落 CORE（既有事件链的容错语义），成员仍获默认组件 |
| H-V1 | 插件供给新 Agent（spec 声明、Handler 命中） | 实例经校验进入装配链，成员可分派任务并返回结果 |
| H-V2 | 插件来源无 Handler / 插件已卸载 | 创建明确失败（无供给） |
| H-V3 | 链上改写 + 供给组合（两个 Handler） | 改写后的 config 到达供给 Handler |
| H-V4 | 无 bus 宿主 | 创建明确失败，不静默回退 |
| H-V5 | claude / codex / adapter / 注册 provider 成员 | 不触发事件，本地构造不变 |

注：R-V7 修订了初稿的"成员准备失败"预期——框架事件链对 handler 异常的
既有语义是隔离跳过、链落 CORE（既有事件链同款），可靠性沿用该语义而非另造
失败路径。

## 8. 修订记录

- 2026-11-25 建档：从 D-20261125-1951-team-extension-mechanism 拆出本扩展点，按现状校准（惰性门接入、
  `build_cli_runtime` 挂载点、provider 分支限定与开放改写面）。
- 2026-11-25 修订：可靠性接入点统一为惰性构建门——`setup_agent` 及整条成员
  构建链实测为同步（建档时误记为异步），事件链挂 `PendingReliabilityRail` 的
  `before_invoke`（先于一切信号），构建结果写回 extras 复用槽保持跨重建复用语义。
- 2026-11-25 修订：handler 异常语义对齐框架既有容错（隔离跳过、链落 CORE），
  验收场景 R-V7 据此更正。
- 2026-11-25 修订：成员 harness 来源扩为四级解析梯——spec 已声明且无已知后端的
  名字经同一 `team.create_harness` 由 Handler 供给未启动实例（无默认 creator；无
  bus / 无 Handler 明确失败，插件卸载后创建失败）。插件接入新 Agent 只需一个
  Handler，无注册面与 spec 判别字段；成员准入不再预拒未知已声明名字，失败移至
  创建期。
- 2026-11-25 修订：create_harness 收窄为插件供给单一职责——注册 provider 分支
  退出链（本地直构为唯一路径，创建治理入非目标，需要时加法接入并恢复 CORE
  creator 概念）；creator 绑定机制随之移除，链尾（CORE）即"无供给"的显式失败。

- 2026-11-25 归档：两个扩展点均已实施——可靠性见
  [F_20261125_1727](../../../feature-impl/F_20261125_1727_team-reliability-harness-events_team-build-reliability-event.md)，
  harness 创建见 [F_20261125_1927](../../../feature-impl/F_20261125_1927_team-reliability-harness-events_team-create-harness-event.md)。
