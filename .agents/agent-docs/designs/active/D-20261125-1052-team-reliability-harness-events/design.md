---
id: D-20261125-1052-team-reliability-harness-events
title: Team 可靠性检测器与成员 Harness 创建事件
slug: team-reliability-harness-events
status: draft
stage: proposals
author: zhanglongmin
author_email: zhanglongmin@huawei.com
reviewers: []
created: 2026-11-25
updated: 2026-11-25
domain: core
modules: [agent_teams]
tags: [team, extension, reliability, harness, events]
scope: agent_teams/extensions（新事件契约）、agent_teams/reliability（工厂接入）、agent_teams/external/cli_agent/spawn.py（harness 创建接入）、extensions/ops_build_handlers/team.py
related: [D-20261125-1951-team-extension-mechanism]
type: D
files: []
---

# Team 可靠性检测器与成员 Harness 创建事件设计方案

## 1. 设计定位与阅读说明

从 [D-20261125-1951](../../archive/D-20261125-1951-team-extension-mechanism/design.md)（母设计，其已落地部分由
[F_100](../../features/agent_teams/F_100_team-extension-wiring.md) 实施归档）拆出，并按
2026-11 的代码现状校准接入点。本设计自包含：事件契约以本文为准，母设计正文作为历史方案
资产不再回改。实施归档将落在新的 feature 文档。

## 2. 背景、目标与范围

### 2.1 背景与问题

Team 扩展机制（`team.monitor_event` / `team.build_policy` / Ops 查询，见 F_100）已交付：插件可订阅团队事件、
改写协作规则、查询数据。成员构建链上剩两个不可定制的环节：

1. **可靠性检测器**：成员的 detectors 由静态 `DetectorsConfig` 配置驱动
   （`build_member_detectors`），插件无法追加或替换检测逻辑。
2. **成员 Harness 创建**：外部成员的 harness 由 `build_cli_runtime` 按
   `external_cli_agents` 条目直接构造 provider 的强类型 config 类，插件无法调整创建
   参数（如改写模型偏好、注入环境变量）或替换实例。

### 2.2 目标与关键场景

| 场景 / 触发条件 | 当前行为 | 目标行为 / 可观察变化 |
| --- | --- | --- |
| 宿主启用可靠性、插件注册 `team.build_reliability` Handler | 检测器固定由配置生成 | Handler 可在默认集合上追加 / 调整 / 短路替换检测器创建函数 |
| 插件查询 `ops.team.reliability_context()` | 不存在（namespace 无此方法） | 返回本次构建的只读可靠性配置快照 |
| 插件注册 `team.create_harness` Handler | harness 创建参数固定 | Handler 可改写白名单字段或短路提供替代 Harness |
| 宿主未接 bus / 未启用可靠性 | — | 两个事件的触发路径全部跳过，行为与不接扩展逐字一致 |

### 2.3 本次范围与非目标

- 本次包含：两个事件（`team.build_reliability` / `team.create_harness`）的输入输出模型、
  匹配规则、CORE 默认实现、宿主接线面，以及两处成员构建链的接入改造。
- 本次不包含：可靠性处置机制改造（Detector / RemediationPolicy / 上报链不动）；
  Harness provider SPI 的任何变化（不新增注册表）；`team.tool.call`（harness 侧事件
  尚不存在）。

## 3. 设计约束、假设与待决问题

- 已确认约束：事件注册 / 匹配 / 校验 / 容错沿用 `agent_teams/extensions/events.py` 的
  既有模式；`TeamReliabilityContext` 的绑定与 `ops.team.reliability_context()` 复刻既有
  `policy_context` 模式（contextvar 快照 + 协议方法）。
- 已确认约束：Detector 保持同步纯逻辑契约（`observe(signal) -> Anomaly | None`），
  扩展链只产出**创建函数**而非实例——每个成员独立实例化，不共享有状态对象。
- 已确认约束：harness 改写白名单 = provider 强类型 config 类的业务字段；
  团队身份、宿主权限、会话、凭证及 checkpoint 不进入改写映射。
- 关键假设：`build_cli_runtime` 是外部成员 harness 创建的收敛入口（团队成员 spawn /
  swarmflow worker / experts 拉起均经它）——已核对三个调用方，开发时再复核 experts 路径。
- 待决问题：无。

## 4. 方案设计

### 4.1 `team.build_reliability`：检测器创建函数集合

触发与链结构同 `team.build_policy`：成员可靠性组件构建或重建时触发一次；
复用缓存的 `reliability_components`（跨 rail 重建复用）不重复触发。

```text
成员构建（异步准备阶段）
  → build_team_reliability_sections 式入口（bind team + reliability context 快照）
    → trigger(team.build_reliability, session)
      → Handler 链：追加 / 调整 / 短路替换
      → CORE：包装 build_member_detectors(config.detectors) 为默认贡献集合
    → TeamReliabilityBuildOutput（tuple[TeamReliabilityFactoryContribution, ...]）
  → 入口校验（类型 / name 唯一性 / create 契约）
  → 对每项 create(context) 实例化 → 现有 build_reliability_components 其余部分照旧
```

**接入点（按现状校准）**——两处消费点形态不同：

| 消费点 | 形态 | 接入方式 |
| --- | --- | --- |
| `agent_configurator.setup_agent` | 异步 | 构建链直接 await 事件（与 policy 构建的装配时机同位） |
| `rails/elements.py` 的 `core.team.reliability` 工厂 | 同步（manifest 装配契约） | **惰性构建门**：构造期存构建目标与配置引用，首次 `before_model_call` 异步走链（`TeamPolicyRail` 同款模式）；无 bus 时保持现有同步构建 |

宿主未启用可靠性（总开关关）时不触发事件——无扩展开销与既有事件的"无 bus 零变化"同语义。

### 4.2 `team.create_harness`：未启动成员 Harness 实例

**接入点（按现状校准）**：`build_cli_runtime` 在 provider config 组装完成之后、
harness 构造之前触发；claude / codex / 三方 provider 三个 backend 分支共用同一
触发位置（config 的 mapping 形态统一进事件、出事件后按 mapping 构造 config 类）。

```text
build_cli_runtime（成员 harness 唯一创建入口）
  → 组装 provider config（现状逻辑：entry + model_config → config 字段）
  → trigger(team.create_harness, session)
      Input: provider 名 + team / member 标识 + config 的 mapping 形态
      → Handler 链：改写 config 白名单字段，或短路返回替代 Harness
      → CORE：按（可能被改写的）mapping 构造 provider config 类并创建 harness
    → TeamHarnessCreateOutput（未启动的 HarnessProtocol 实例）
  → 校验：实例满足 HarnessProtocol 与成员能力要求
  → 现有 ExternalHarnessMemberRuntime 装配链照旧（绑定工具 / Policy / 启动 / 恢复）
```

- **改写白名单**：Input 的 `config` 只暴露 provider config 类的业务字段（模型偏好、
  环境变量、超时参数等）；未映射字段拒绝改写（入口校验报错，不静默剥离——同
  `update_task` 对偷传参数的处置原则）。
- **短路约束**：替代实例必须满足 HarnessProtocol 且与恢复需求兼容（resume 时须支持
  checkpoint 所属 provider 的恢复能力；不兼容则明确失败，不静默新建会话）。Handler
  在调用 `next_handler` 后丢弃 CORE 已建实例的，须按公共协议释放其资源。
- 恢复路径：替代实例读 checkpoint 与 Policy 投递基线的逻辑归
  `ExternalHarnessMemberRuntime` 现状，本事件不介入。

### 4.3 Pattern 匹配

- `team.build_reliability`：`role` / `team_name` / `member_name`（同
  `team.build_policy` 的三字段）。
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
    provider: str                         # "claude" / "codex" / 三方 provider 名
    config: dict[str, Any]                # provider config 类业务字段的 mapping 形态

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
3. **`team.create_harness` 挂 `build_cli_runtime` 而非 manifest 工厂**：团队成员的实际
   创建链是强类型 config 直构（不经 `create_harness(manifest, ...)` 工厂）；挂
   config 组装与 harness 构造之间，覆盖三个 backend 分支且 config 字段天然构成
   改写白名单。母设计预想的"resolve_provider + provider.create"路径在现状中只服务
   manifest / template 体系，不是成员创建的收敛入口——这是本次校准对母设计的
   最大修正。
4. **白名单改写、拒绝静默剥离**：与 `update_task` 偷传参数处置同原则——改写越界
   即报错，避免插件以为改写成功而实际未生效。
5. **内建名遮蔽**：工厂函数命名避开内建名（`list` 遮蔽教训，F_100）。

## 7. 验收场景（定义预期，执行归开发记录）

| ID | 场景 | 预期 |
| --- | --- | --- |
| R-V1 | 宿主启用可靠性 + 无插件 | 检测器集合与纯配置驱动逐字一致 |
| R-V2 | 插件追加检测器贡献 | 成员的 monitor 消费到追加的 Detector |
| R-V3 | 插件短路替换集合 | 默认集合不构建，替代集合生效 |
| R-V4 | `ops.team.reliability_context()` | CORE 与 Handler 读到同一快照；链外调用报错 |
| R-V5 | 宿主未启用可靠性 | 事件不触发，零开销 |
| R-V6 | 惰性门（elements 路径） | rail 构造期不等待事件；首次模型调用前完成构建 |
| H-V1 | 插件改写 config 白名单字段 | 改写生效（实例按新参数创建） |
| H-V2 | 插件改写白名单外字段 | 入口报错拒绝，不静默剥离 |
| H-V3 | 插件短路返回替代 Harness | 实例经 HarnessProtocol 校验后进入装配链；恢复不兼容明确失败 |
| H-V4 | Handler 丢弃 CORE 实例 | 按公共协议释放，无资源泄漏 |
| H-V5 | 无 bus | harness 创建行为与现状逐字一致 |

## 8. 修订记录

- 2026-11-25 建档：从 D-20261125-1951 拆出本扩展点，按现状校准（惰性门接入、
  `build_cli_runtime` 挂载点、强类型 config 白名单）。
