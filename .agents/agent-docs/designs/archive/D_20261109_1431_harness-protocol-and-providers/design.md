---
id: D-20261109-1431-protocol-and-providers
type: D
title: Harness 协议与 Provider 扩展
slug: protocol-and-providers
status: shipped
stage: archive
author: henry hu
reviewers: ["用户（本会话）"]
created: '2026-11-09'
updated: '2026-11-10'
approved-date: '2026-11-09'
archived-date: '2026-11-09'
domain: protocol
modules:
- harness
- external-harness
legacy_module_refs:
- harness
module_note: Harness 负责公开协议、工厂和通用 Provider 基础设施；External Harness 负责 Claude Code、Codex 与 DSH 的运行适配和能力声明。以 harness 为首项，协作范围对应本文启动配置和回合契约。
tags:
- harness-protocol
- provider
- manifest
- capability
scope: 公开 Harness SPI、Manifest 装配、IO 适配、Provider 发现与能力协商
related:
- D-20261109-1431-external-harness-members
- D-20261109-1431-native-harness-runtime
files: []
path_topic: harness-protocol-and-providers
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。实施范围与验证结果按正文原版本解释。
---

# Harness 协议与 Provider 扩展

## 1. 设计定位与阅读说明

本文根据现行代码和历史 F 补记宿主与 Provider 的公共边界。设计目标是让独立应用与 Team 使用同一套会话、回合和交互契约，同时保留不同 CLI、SDK 和原生引擎的能力差异。现行接口以 [Harness Providers 规约](../../../specs/harness/S_19_harness-providers.md) 和 [HarnessProtocol](../../../../../openjiuwen/harness_protocol/protocol.py) 为准。

## 2. 背景、目标与范围

宿主要从一份 AgentTemplate 选择运行引擎、提交输入、接收输出并响应交互。如果每种引擎都要求宿主理解私有消息、回合边界和配置字段，接入和升级成本会随引擎数量增长。Provider 还需要面向 Team 之外的应用独立构造。

方案覆盖公开协议、串行回合骨架、IO 适配、Manifest 工厂、Provider 发现与模型能力协商。Team 成员的身份、模型池策略和检查点存储见 [Team 外部 Harness 成员接入](../D_20261109_1431_external-harness-members/design.md)。原生执行与 native_v2 恢复见 [NativeHarness 执行与恢复](../D_20261109_1431_native-harness-runtime/design.md)。SDK 私有错误分类、工具安装策略和业务宿主的 UI 不在本设计范围。

## 3. 设计约束、假设与待决问题

- 协议只定义宿主与 Provider 共同理解的值对象、状态和事件。已有 Provider 通过 card 声明可选能力，宿主按能力调用。
- AgentTemplate 是构造输入。Provider 专属选项由实现拥有，显式配置覆盖工厂从 Manifest 派生的同名配置。
- 本文限定为代码已体现的公共边界。无需统一各厂商的模型目录，也无需保证所有 Provider 都支持检查点、回退或模型切换。

## 4. 总体方案与设计取舍

```mermaid
flowchart LR
    A[宿主与 AgentTemplate] --> B[Manifest 工厂]
    B --> C[Provider 解析与能力声明]
    C --> D[HarnessProtocol 实例]
    A --> E[HarnessIOAdapter]
    E -->|输入与交互应答| D
    D -->|回执与事件| E
```

箭头表示构造或调用方向，运行期由事件通道返回回执关联的输出。

- **协议与实现分层。** 使用公共回合与交互模型，厂商事件在 Provider 内映射。宿主只依赖可声明的能力。代价是 Provider 需要把私有行为转译成稳定契约，并对无法提供的能力明确收口。
- **工厂与宿主分开。** 统一工厂可独立构造引擎。Team 复用 Provider 解析、模型映射与 IO 接口，并自行注入团队上下文。由此避免把成员身份或模型池变成公共协议的必需字段。
- **扩展保持兼容。** 模型发现与切换由独立的可选 `HarnessModelControl` 表达。把方法加入基础 Protocol 会改变结构兼容性，此方案延续已有第三方实现的最小接口。
- **Provider 映射模型，骨架处理认证回退。** 宿主提交 `ModelChoice` 并决定是否确认回退。骨架统一编排重连、确认和同回合重试，Provider 实现重连和事件钩子，避免每家各维护一套回退循环。

## 5. 详细设计

### 5.1 模块责任、调用与事件

| 入口或对象 | 责任与不变量 |
| --- | --- |
| [HarnessProtocol 与 HarnessProvider](../../../../../openjiuwen/harness_protocol/protocol.py) | Provider 通过 card 声明能力，构造时返回协议实例。start/stop 划定运行周期，send 的 receipt 表示输入受理，回合是否完成由终态事件表达。 |
| [SerializedTurnHarness](../../../../../openjiuwen/harness_providers/base.py) | 串行推进已受理的回合，隔离命令与事件缓冲，提供生命周期、交互和模型切换共用语义。 |
| [HarnessIOAdapter](../../../../../openjiuwen/harness_providers/io_adapter.py) | 把宿主输入映射成 HarnessInput，把输出与交互请求映射回宿主消费接口。Provider 维持会话与回合事实，适配器维持宿主消费状态。 |
| [Manifest 工厂](../../../../../openjiuwen/harness_providers/factory.py) | create_harness 构造实例，build_harness_context 组装启动上下文。宿主显式启动；Context 可携带宿主能力、检查点和 sink。 |

`send()` 返回输入受理回执。排队输入在受理时获得新的 `turn_id`。`STEER` 仅在 Provider 声明能力且已有运行中的活动回合时受理。骨架生成独立的 `message_id`，在调用 Provider 的 `_steer()` 时传入该标识，受理回执沿用活动回合的 `turn_id`。Provider 将厂商内部的后续输出归入这个公共 Turn，即使引导输入由单独的厂商周期处理。每个公共 Turn 各有一个 `STARTED` 和一个终态事件，宿主按 `turn_id` 消费。Claude 的私有回执、降级和结算见 [Harness Providers S](../../../specs/harness/S_19_harness-providers.md)。

`events()` 持续到本次 start/stop 周期结束，`turn_events()` 则按顺序消费下一个未读回合，直到 `FINISHED`、`ABORTED` 或 `FAILED`。指定 Turn ID 只校验下一回合，暂停和恢复保持该回合的游标开启。两个入口共用观察通道，同时只能启用一个游标。

Harness 处于空闲且队列为空时立即应用可选模型选择；已有活动或排队回合时暂存到下一回合。延后应用失败会发出诊断并沿用原模型。

### 5.2 发现、配置与回退

1. 解析顺序为内置 Provider、进程内显式注册、安装包 `openjiuwen.harness_providers` entry point。内置保留名优先，未知或不可加载的实现报错。
2. 安装分发包的 `RECORD` 指纹变更时，后续解析清理相应导入缓存并重新加载。已经构造的 Harness 继续持有原实例。
3. `provider_model_config` 根据模型选择调用 Provider 的可选配置 SPI。端点模型需要 `ENDPOINT_MODELS`，认证回退需要 `AUTH_FALLBACK`；配置层拒绝能力不匹配的显式选择。
4. 活动回合返回 `auth_required`、尚未请求中止且本周期未激活过回退时，骨架按 Provider 提供的回退载荷尝试重连，请求宿主确认。确认后发布激活事件并重放原回合一次；拒绝或确认处理失败时尝试恢复主端点并保留原失败。主端点恢复也可能失败。宿主通过交互请求和应答确认回退，凭证由配置方提供。

### 5.3 Provider 启动配置

#### DSH 启动与 MCP

DSH SDK 保持可选依赖，在启动时加载。当前卡片声明 `MCP_TOOLS` 和 `ENDPOINT_MODELS`。每次公共 Turn 对应一次输入接收到下一次整 Agent idle 的区间。启动要求恢复或收到 checkpoint 时拒绝装配。 [DSH Harness](../../../../../openjiuwen/harness_providers/dsh/harness.py)

DSH Provider 在启动时把宿主上下文中的 stdio 和 HTTP MCP 定义转换为原生 MCP client 配置。Provider 校验名称及 transport，为 MCP client 设置 `failOnStartupError`。启动参数引用临时 patch，提示词和 MCP 配置数据通过子进程环境传入。停止或启动回滚时清理临时 overlay。 [DSH 配置转换](../../../../../openjiuwen/harness_providers/dsh/composition.py) · [DSH 启动和清理](../../../../../openjiuwen/harness_providers/dsh/harness.py)

#### 系统提示词模式

系统提示词模式由 Provider 配置解释。DSH 默认 `replace`，只替换原生 persona 前缀。显式 `append` 时加入独立宿主指令段，其余原生段保留。独立 Codex Provider 配置类默认 `append`，连接时读取生效的开发者指令，再追加宿主指令。`replace` 直接传入宿主指令。Claude Provider 默认追加到原生 preset。 [DSH 装配](../../../../../openjiuwen/harness_providers/dsh/composition.py) · [Codex 配置](../../../../../openjiuwen/harness_providers/codex/config.py) · [Codex 指令组装](../../../../../openjiuwen/harness_providers/codex/options.py) · [Claude 指令组装](../../../../../openjiuwen/harness_providers/claudecode/options.py)

Team 可显式下发模式。当前 Team 的 Codex 专用成员构造在未设置模式时传入 `replace`，该值来自成员构造层。安装包 Provider 路径只在 Team 显式配置时下发该字段。 [Team 成员构造](../../../../../openjiuwen/agent_teams/external/cli_agent/spawn.py)

#### 可移植技能（Portable Skills）

非原生 Provider 的工厂配置可从 manifest 的 `skills` 补齐声明，显式 Provider 配置优先。Team 外部成员可将技能和冲突策略传给 Provider。构造阶段只校验并保存声明。启动时，Claude、Codex、DSH 优先使用 `HarnessContext.cwd`，其次是 Provider 配置中的 `cwd`，两者均未指定时安装器使用进程当前目录。来源可以是单个技能包或技能库。`enabled_skills` 非空时按声明名称筛选，省略或为空时将发现的包全部纳入复制候选。完整包复制到各自的项目扫描目录 `.claude/skills`、`.agents/skills`、`.dsh/skills`，由目标 CLI 负责发现和调用。 [工厂配置](../../../../../openjiuwen/harness_providers/factory.py) · [Team 传递入口](../../../../../openjiuwen/agent_teams/spawn/external_cli_spawn.py) · [技能安装器](../../../../../openjiuwen/harness_providers/skills.py)

本地 Claude 或 Codex 成员配置了技能，且 Team 宿主项目目录与成员的工作目录不同时，Team 会在构造运行时前先复制到宿主项目。Provider 启动时仍按成员生效工作目录处理同一份配置。 [Team 项目与工作树用例](../../../../../tests/unit_tests/agent_teams/external/test_external_cli_spawn.py)

默认 `skip` 保留已有同名包。`replace` 按包暂存完整新副本，切换到新目录失败时恢复该包的旧目录，先前已安装的包保留。`append` 在名称冲突时为副本分配唯一名称，并同步改写副本的技能名。复制后的技能作为项目文件保留，停止运行时不会清理。Claude 使用自定义传输且配置了技能时拒绝启动，SSH 接入也适用此限制。 [Claude 启动边界](../../../../../openjiuwen/harness_providers/claudecode/harness.py) · [复制和冲突用例](../../../../../tests/unit_tests/harness_providers/test_skills.py)

## 6. 影响面与实施设计

| 实施单元 | 边界与依赖 |
| --- | --- |
| 协议和 IO 适配 | 回合、交互、能力及宿主输入输出映射可用替身 Provider 独立验证。 |
| Manifest 与 Provider 扩展 | 独立于 Team 验证构造、配置、发现优先级、坏包报错及热替换。 |
| 模型与回退协商 | Provider 骨架验证端点能力、宿主确认和回合结果；Team 自身的持久化由接入设计验证。 |

当前契约沿用已有 S，本次补记不引入新的协议版本或开发计划。

## 7. 兼容与迁移

已有 Provider 可继续实现最小协议并保留私有配置。新增可选能力由 card 和可选接口共同暴露。替换安装包只影响后续解析，运行中的实例通过正常停止和重新构造切换版本。

## 8. 验证设计与通过条件

| 验证 ID | 操作 | 通过条件 |
| --- | --- | --- |
| D-20261109-1431-protocol-and-providers-V-01 | 用 Manifest 与工厂构造替身 Provider，提交排队和引导输入，分别消费两种事件视图。用 Claude 替身传输验证同一回合跨厂商周期的收口。 | 无 Team 上下文也能按回执追踪正确回合。引导输入使用独立消息标识并沿用当前回合，厂商多周期输出由同一公共终态收口。回合视图只在终态结束，第二个并发游标被拒绝。 |
| D-20261109-1431-protocol-and-providers-V-02 | 用同名内置与安装实现、损坏的 entry point 以及变化的 RECORD 重复解析 | 内置优先，坏包报告失败，热替换仅改变后续构造。 |
| D-20261109-1431-protocol-and-providers-V-03 | 提交能力不符的模型配置，分别确认和拒绝认证回退 | 配置失败可定位；确认触发原回合重试，拒绝保留原失败且不报告回退已激活。 |

验证入口包括 [串行骨架用例](../../../../../tests/unit_tests/harness_providers/test_base.py)、[Claude Provider 用例](../../../../../tests/unit_tests/harness_providers/test_claudecode.py)和 [Provider 发现用例](../../../../../tests/unit_tests/harness_providers/test_provider_discovery.py)。历史执行结果见关联 F。

## 9. 设计风险与已知限制

不同 Provider 支持的动作和输出细节存在差异，宿主需依据能力消费。替换分发包不会改变已有实例，厂商 SDK 会话是否可续由对应 Provider 的能力和策略决定。

## 10. 按日期记录的评审与设计修订

| 日期 | 评审人 / 确认方 | 主题 | 结论 | 依据 |
| --- | --- | --- | --- | --- |
| 2026-11-09 | 用户（本会话） | 设计补记正文与已实现范围 | 确认正文并同意归档 | 按当前代码确认本设计覆盖的已实现范围。历史验证证据见关联 F。 |
| 2026-11-10 | 用户（本会话） | Portable Skills 文档补记 | 确认按现有实现补记 §5.3 并关联 F_101 | 历史验证证据沿用 F_101。 |
| 2026-11-10 | 用户（本会话） | STEER 回合边界与 Claude 实施归属 | 确认补记 §5.1 并关联 Harness F_05 | 以串行骨架及 Claude Provider 实现为准，历史证据保留在 F_05。 |

## 11. 参考与交接

### 直接实施记录

- [F_94 公共协议与会话、回合及交互契约（F_20261107_1732_agent-teams-external-harness-protocol）](../../../features/agent_teams/F_94_external-harness-protocol.md)。定义与实现公共 Harness SPI。
- [F_03 Provider 工厂及 IO 适配（F_20261107_1732_harness-providers-and-manifest-factory）](../../../features/harness/F_03_harness-providers-and-manifest-factory.md)。落实独立构造、上下文装配和 IO 适配。
- [F_07 第三方 Provider 包发现（F_20261107_1732_harness-third-party-harness-provider-packages）](../../../features/harness/F_07_third-party-harness-provider-packages.md)。落实安装包 entry point 发现与接入。
- [F_10 已安装 Provider 热替换（F_20261107_1732_harness-hot-replacing-installed-providers）](../../../features/harness/F_10_hot-replacing-installed-providers.md)。落实按 RECORD 指纹重新导入的后续解析行为。
- [F_08 Provider 自有模型映射（F_20261107_1732_harness-provider-owned-model-config）](../../../features/harness/F_08_provider-owned-model-config.md)。落实 ModelChoice 到 Provider 配置的映射与能力门控。
- [F_09 认证回退作为协议能力（F_20261107_1732_harness-auth-fallback-as-a-protocol-capability）](../../../features/harness/F_09_auth-fallback-as-a-protocol-capability.md)。落实认证回退协议和共用骨架。

- [F_99 DSH 启动能力适配](../../../features/agent_teams/F_99_dsh-composition-capabilities.md#已落地能力) 对应 §5.3 的启动时 MCP 装配。
- [F_100 系统提示词模式](../../../features/agent_teams/F_100_harness-system-prompt-modes.md#接口) 对应 §5.3 的追加和替换行为。

- [F_101 Portable Skills](../../../features/agent_teams/F_101_portable-skills-for-external-harnesses.md)落实 §5.3 的技能配置、启动前复制及冲突策略。

- [Harness F_05 Claude 投递回执与回合边界（F_20261107_1732_harness-claude-turn-boundary-from-delivery-receipts）](../../../features/harness/F_05_claude-turn-boundary-from-delivery-receipts.md) 对应 §5.1 的 `STEER` 消息标识与同一公共 Turn 的终态边界。

### 背景与跨范围引用

- [F_95「固定 DSH 的外部 Turn 边界」](../../../features/agent_teams/F_95_dsh-external-harness-adapter.md#2-固定-dsh-的外部-turn-边界)和[「DSH SDK 保持 optional dependency」](../../../features/agent_teams/F_95_dsh-external-harness-adapter.md#4-dsh-sdk-保持-optional-dependency)记录首版 DSH 的回合定义与依赖边界。通用成员适配见 Team 外部 Harness 成员接入 D，当前 MCP 启动装配见 F_99。

- [F_96 Provider 骨架与成员迁移](../../../features/agent_teams/F_96_protocol-harness-providers-and-member-migration.md#2-一个串行-turn-骨架)、[F_113 可选模型控制](../../../features/agent_teams/F_113_external-harness-builtin-model-selection.md#1-协议可选的-harnessmodelcontrolharness_protocol增量-minor) 及 [F_112 观测事件](../../../features/agent_teams/F_112_harness-protocol-trajectory-observation.md#1-协议modelrequestevent) 提供通用层细节，整份记录的实施归属见 [Team 外部 Harness 成员接入](../D_20261109_1431_external-harness-members/design.md)。

### 实施归属补充

- [DSH External Harness Adapter](../../../features/agent_teams/F_95_dsh-external-harness-adapter.md)。DSH Provider 首版回合、依赖与能力协商的实施。当前 DSH 声明 MCP 和端点模型，协议 checkpoint 仍不可恢复。Team 的事件投影由外部成员 D 按章节说明。

当前实现入口 [harness.py](../../../../../openjiuwen/harness_providers/dsh/harness.py)。

### 关联设计补充

- [Harness 声明式装配与可选 Rail](../D_20261113_0933_agent-assembly/design.md)。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../specs/S_20261013_harness-providers.md#claude-回执与回合结算`


### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_95_dsh-external-harness-adapter.md · 元信息](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/.agents/agent-docs/features/agent_teams/F_95_dsh-external-harness-adapter.md#%E5%85%83%E4%BF%A1%E6%81%AF)。
