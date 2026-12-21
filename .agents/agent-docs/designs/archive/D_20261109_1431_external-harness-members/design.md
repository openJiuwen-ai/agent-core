---
id: D-20261109-1431-external-harness-members
type: D
title: Team 外部 Harness 成员接入
slug: external-harness-members
status: shipped
stage: archive
author: henry hu
reviewers: ["用户（本会话）"]
created: '2026-11-09'
updated: '2026-11-09'
approved-date: '2026-11-09'
archived-date: '2026-11-09'
domain: harness
modules:
- agent-teams
tags:
- external-harness
- team-member
- checkpoint
- provider
scope: Team 外部成员构造、宿主能力、成员会话、模型状态及轨迹归属
related:
- D-20261109-1431-protocol-and-providers
- SDD-0016
- SDD-0022
files: []
path_topic: external-harness-members
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。实施范围与验证结果按正文原版本解释。
---

# Team 外部 Harness 成员接入

## 1. 设计定位与阅读说明

本文补记 Team 将外部协议 Harness 接成团队成员的设计。从成员配置、启动和工具接入读起，再看模型、会话恢复及轨迹。通用契约见 [Harness 协议与 Provider 扩展](../D_20261109_1431_harness-protocol-and-providers/design.md)。当前宿主行为以 [外部成员运行时规约](../../../specs/agent_teams/S_27_external-harness-member-runtime.md) 为准。

## 2. 背景、目标与范围

团队已经有成员身份、模型池、工具权限、子会话和状态通知。外部运行引擎有独立的输入输出、会话标识和能力。仅能用公开工厂构造一个 Provider，仍不足以在 Team 中启动、协作和恢复该成员。若每种 Provider 都各自对接 Team，会重复维护同样的宿主规则。

本设计覆盖 Team 的后端分派、通用成员运行时、团队工具接入、成员检查点、模型选择与回退持久化以及轨迹绑定。保留旧子进程适配器的分派边界。Claude/Codex 的 SDK 错误分类、厂商会话重连和端点策略继续由 [SDK 可靠性设计](../D_20260821_third-party-agent-reliability/design.md) 维护。

## 3. 设计约束、假设与待决问题

- [Agent Teams 架构](../../../architecture/agent-teams/architecture.md) 管理成员和团队生命周期。Team 运行时拥有成员 child AgentSession 和成员记录，Provider 拥有远端会话与运行期回合事实。
- 团队工具与模型策略以配置和声明能力为前提。Provider 能被发现，仅表示可尝试构造；MCP、端点模型及恢复能力分别协商。
- 第三方包的上传与配置 UI 由宿主产品维护。本文限定 Core 的成员接入。

## 4. 总体方案与设计取舍

```mermaid
flowchart LR
    A[团队成员配置] --> B[后端分派与 Provider 解析]
    B --> C[ExternalHarnessMemberRuntime]
    C -->|协议 IO 与宿主能力| D[Provider Harness]
    C -->|检查点及成员上下文| E[成员子会话]
    D -->|回合与交互事件| C
    C -->|状态与成员归属| F[团队控制器和轨迹]
```

- **统一成员宿主。** SDK 和已安装的协议 Provider 复用同一运行时。厂商能力差异由 card 与 Provider 处理，团队使用稳定的成员入口。旧子进程适配器仍走原分派路径。
- **状态按成员隔离。** Provider 检查点信封存入该成员的 child AgentSession，并按 backend 匹配恢复。宿主保留策略选择权，Provider 解释信封里的私有数据。该设计允许团队恢复成员，同时避免把远端进程状态假定为可迁移。
- **模型先提交再下发。** 成员模型选择先写团队记录，再尝试应用到活成员。下发未生效时保留已提交选择，供后续启动使用。认证回退由宿主确认与持久化门控制；厂商重连留在 Provider。
- **轨迹由宿主标注归属。** Team 绑定记录器并声明观测能力，Provider 统一产出协议事件。历史上将 SDK 通知直接转给 Team 解析，会使回合关联与成员归属依赖私有事件和上下文。

## 5. 详细设计

### 5.1 构造与能力接入

1. Team 读取成员配置，通过 [后端注册表](../../../../../openjiuwen/agent_teams/external/cli_agent/backends.py) 区分内置 SDK、子进程适配器和第三方协议 Provider。已安装包不得抢占内置及适配器保留名。
2. [成员构造](../../../../../openjiuwen/agent_teams/external/cli_agent/spawn.py) 为协议路径创建 Harness，再封装为 ExternalHarnessMemberRuntime。团队端点模型要求 `ENDPOINT_MODELS`，来自模型池的回退还要求 `AUTH_FALLBACK`。Team 在启动前移除能力不匹配的端点或回退配置，内置模型选择继续交给 Provider 映射。
3. 第三方协议成员在 Team 开启 MCP 注入且 Provider 声明 `MCP_TOOLS` 时绑定团队 stdio MCP 服务。Team 传入成员 join 描述与必要环境，MCP 子进程据此绑定成员身份。缺少该能力时，成员可在没有此工具通道的情况下启动。
4. 运行时在 start 时建立成员会话、合成 HarnessContext、注入可用的 sink 与观测能力，随后启动适配器。适配器启动失败时，运行时记录失败并尝试收尾子会话；显式 stop 也会收尾子会话及已绑定资源。

`spawn_teammate` 是 AI 队友的统一登记入口。缺省 `cli_agent` 时走本地 `register_teammate`。Team 声明了外部 CLI 类型时，工具才公开 `cli_agent` 和 `external_cli`。外部分支先校验类型、模型选项与本地专属参数，再由 `register_external_cli_member` 登记，复用 `spawn_expert` 和调度模式内联成员的外部登记逻辑。登记要求所选类型在 Team 的静态配置中声明，并通过已知后端和适用的 SDK 依赖检查。登记完成后仍按成员配置和后端能力构造运行时。 [队友工具与共享登记](../../../../../openjiuwen/agent_teams/tools/tool_member.py) · [登记校验](../../../../../openjiuwen/agent_teams/tools/team.py)

### 5.2 数据归属与恢复

| 数据 | 权威与消费边界 |
| --- | --- |
| 成员身份与模型选择 | Team 持久化成员记录，启动时重建上下文和 Provider 配置。运行中变更的应用状态由下发结果反映。 |
| Provider 检查点 | [成员运行时](../../../../../openjiuwen/agent_teams/external/member_runtime.py) 将带 backend 的信封写入成员子会话；读取时仅采用匹配 backend 的记录。 |
| 远端会话与回合 | Provider 验证检查点并恢复自己的会话。Team 通过适配器消费 receipt、回合、交互和失败。 |
| 成员轨迹 | Team 为当前成员会话绑定记录器；是否请求模型观测取决于绑定结果。Provider 内部的模型观测与团队的轨迹归属分别维护。 |

运行时优先使用宿主传入的检查点，否则从该成员子会话读取 backend 匹配的信封。启用 `resume_external_backend` 且有检查点时，向 Provider 传入 `REQUIRE_RESUME`。缺失时，`require_checkpoint=True` 会拒绝启动；兼容分支会告警，并在标准成员入口沿默认 `NEW` 启动新会话。普通启动有检查点且原策略为 `NEW` 时改用 `RESUME_IF_AVAILABLE`，检查点信封和远端会话仍由 Provider 校验。

该检查点用于外部 Provider 会话。Team 原生 Leader 的待续标记及公开 `native_v2` 快照见 [NativeHarness 执行与恢复](../D_20261109_1431_native-harness-runtime/design.md#52-team-leader-恢复)。

### 5.3 模型调整、回退与异常

成员的内置模型、池模型和静态配置按现行成员契约选择。运行中修改内置模型时，先写成员记录，再经 `set_model_selection` 尝试应用；当前回合与后续生效时点沿用 Provider 契约。Provider 的回退确认请求由宿主处理。绑定了持久化钩子时，只有成员模型提升成功才确认；失败时拒绝，原错误和端点恢复交由 Provider。未绑定钩子的宿主沿用运行时的默认确认行为。

## 6. 影响面与实施设计

| 实施单元 | 边界与依赖 |
| --- | --- |
| 分派与构造 | 覆盖 Team 配置、保留名、已安装 Provider 解析和 MCP 能力。 |
| 运行时与恢复 | 覆盖成员会话、Provider 检查点、启动失败清理与成员状态通知。 |
| 模型与轨迹 | 覆盖成员模型状态、回退确认、观测订阅和成员归属，公共协议由第一份 D 承担。 |

沿用当前 Team 架构和 S，本次补记不引入新宿主协议或计划。

## 7. 兼容与迁移

既有 SDK 成员与第三方协议成员共享宿主逻辑。旧子进程适配器保持原接入链。缺少匹配检查点的兼容与严格行为分别验证；持久化的模型选择以团队记录为准，应用到活成员的时间依赖 Provider 生命周期和可选能力。

## 8. 验证设计与通过条件

| 验证 ID | 操作 | 通过条件 |
| --- | --- | --- |
| D-20261109-1431-external-harness-members-V-01 | 构造已安装 Provider 成员，分别开关 MCP 注入并改变 Provider 能力 | 选中通用成员运行时；MCP 注入和能力均满足时绑定团队工具；保留名沿原分派。 |
| D-20261109-1431-external-harness-members-V-02 | 为两个成员注入匹配、错 backend 和缺失的检查点 | 恢复使用本成员匹配指针；严格模式缺指针时拒绝；兼容分支有明确反馈。 |
| D-20261109-1431-external-harness-members-V-03 | 注入模型更新及回退持久化失败，并发出观测事件 | 选择持久化与下发状态可区分；持久化失败拒绝回退；轨迹归入对应成员。 |

[成员运行时用例](../../../../../tests/unit_tests/agent_teams/external/test_member_runtime.py) 提供验证入口，历史执行结果保留在 F。

## 9. 设计风险与已知限制

实际可恢复性取决于 Provider 的会话恢复能力。MCP 未启用时成员仍可运行，其工具权限不会由 Team 自动扩展。厂商专属重连与错误分类的边界见既有可靠性设计。

## 10. 按日期记录的评审与设计修订

| 日期 | 评审人 / 确认方 | 主题 | 结论 | 依据 |
| --- | --- | --- | --- | --- |
| 2026-11-09 | 用户（本会话） | 设计补记正文与已实现范围 | 确认正文并同意归档 | 按当前代码确认本设计覆盖的已实现范围。历史验证证据见关联 F。 |

## 11. 参考与交接

### 直接实施记录

- [F_96 Claude/Codex 成员迁入公共运行时（F_20261107_1732_agent-teams-protocol-harness-providers-and-member-migration）](../../../feature-impl/F_20260909_protocol-harness-providers-and-member-migration.md)。落地 Team 成员迁移与 ExternalHarnessMemberRuntime，Provider 共用部分供协议设计引用。
- [F_117 已安装 Provider 加入 Team（F_20261107_1732_agent-teams-third-party-harness-provider-members）](../../../feature-impl/F_20261012_third-party-harness-provider-members.md)。落地后端分派与第三方 Provider 复用统一成员运行时。
- [F_112 协议事件驱动成员轨迹（F_20261107_1732_agent-teams-harness-protocol-trajectory-observation）](../../../feature-impl/F_20260917_harness-protocol-trajectory-observation.md)。落地宿主能力订阅与成员轨迹归属，通用观测事件供协议设计引用。
- [F_113 成员内置模型与 effort（F_20261107_1732_agent-teams-external-harness-builtin-model-selection）](../../../feature-impl/F_20260918_external-harness-builtin-model-selection.md)。落地 Team 模型目录、成员选择持久化及下发，通用模型控制供协议设计引用。

- [F_22 外部 CLI 登记与 MCP 注入](../../../feature-impl/F_20260525_external-cli-spawn-member-and-mcp-injection.md)记录外部成员的早期静态配置校验、SDK 依赖检查和 MCP 接入。现行队友入口及后端分派见 §5.1。

- [F_127 外部 CLI 入口并入 spawn_teammate](../../../feature-impl/F_20261022_merge-spawn-external-cli-into-spawn-teammate.md#决策) 对应 §5.1 的队友登记与分派。

### 背景与跨范围引用

- [F_25 Adapter](../../../feature-impl/F_20260527_external-cli-hardening-and-gemini.md#adapterexternalcli_agentadapterspy)记录本设计涉及的 Gemini 子进程启动与带外 MCP 注册。
- [源自 F_95 的通用 MemberRuntime 适配](../../../feature-impl/F_20260820_dsh-external-harness-adapter.md#1-增加通用-memberruntime-adapter) 记录早期外部成员运行时的事件投影和交互能力边界。
- [F_08 Provider 自有模型映射](../../../feature-impl/F_20261012_provider-owned-model-config.md#决策) 和 [F_09 认证回退能力](../../../feature-impl/F_20261013_auth-fallback-as-a-protocol-capability.md#决策) 说明 Team 消费的公共能力，整份记录归属 [Harness 协议与 Provider 扩展](../D_20261109_1431_harness-protocol-and-providers/design.md)。
- [OTel 轨迹采集设计](../../proposals/D_20260915_trajectory-observability-framework/design.md) 维护轨迹的公共语义。本文只承担外部成员的订阅和归属。

### 实施归属补充

- [Team 通用 MemberRuntime 适配](../../../feature-impl/F_20260820_dsh-external-harness-adapter.md#1-增加通用-memberruntime-adapter)。实现源自 F_95 第 1 项，覆盖协议事件投影、上下文投递和能力降级。DSH 回合和能力声明由 Harness 协议与 Provider D 维护。
- [External CLI Member Hardening, Team-Rail System Prompt, Gemini, and Live Output Surfacing](../../../feature-impl/F_20260527_external-cli-hardening-and-gemini.md)。旧外部 CLI 的 Adapter、Gemini MCP 注册、启动提示词和输出接线。流汇聚仍由成员流 D 维护，旧 CLI 接线与公共 Provider 的运行时分别说明。

当前实现入口 [adapters.py](../../../../../openjiuwen/agent_teams/external/cli_agent/adapters.py) · [runtime.py](../../../../../openjiuwen/agent_teams/external/runtime.py) · [member_runtime.py](../../../../../openjiuwen/agent_teams/external/member_runtime.py)。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../feature-impl/F_20260820_external-harness-members_member-runtime-adapter.md#1-增加通用-memberruntime-adapter`
- `../../../feature-impl/F_20260820_external-harness-members_member-runtime-adapter.md`
