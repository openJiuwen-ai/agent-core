---
id: D-20261109-1431-native-harness-runtime
type: D
title: NativeHarness 执行与恢复
slug: native-harness-runtime
status: shipped
stage: archive
author: henry hu
reviewers: ["用户（本会话）"]
created: '2026-11-09'
updated: '2026-11-16'
approved-date: '2026-11-09'
archived-date: '2026-11-09'
domain: harness
modules:
- agent-teams
- harness
legacy_module_refs:
- agent-teams
module_note: Agent Teams 负责 NativeHarness 执行内核、Team 包装和团队恢复编排；Harness 负责公开 native_v2 的工厂接入及协议契约。以 agent-teams 为首项，协议快照与 Team pending_resume 分别维护。
tags:
- native-harness
- task-loop
- pause
- checkpoint
scope: NativeHarness 任务循环、Team 包装、iteration 控制及 Team 和 native_v2 的恢复边界
related:
- D-20261109-1431-protocol-and-providers
- SDD-0006
- D-20261109-2248-runtime-lifecycle
files: []
path_topic: native-harness-runtime
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。实施范围与验证结果按正文原版本解释。
---

# NativeHarness 执行与恢复

## 1. 设计定位与阅读说明

本文补记 NativeHarness 的任务执行、暂停中断和恢复边界。先看一次输入如何推进原生任务，再区分 Team Leader 的冷恢复与公开 native_v2 的协议检查点。现行约束见 [Harness 交互契约](../../../specs/agent_teams/S_18_harness-interaction-contract.md) 和 [会话与恢复规约](../../../specs/agent_teams/S_04_session-and-recovery.md)。

## 2. 背景、目标与范围

长任务可能经过多个任务轮次和工具调用。宿主希望暂停后继续已有工作，也需要中止当前执行并接受新输入。恢复时如果仅靠重发用户输入，可能破坏工具调用配对、追加重复用户消息，或者让上下文已恢复的 Leader 丢失继续工作的时机。

范围包括 NativeHarness 驱动的 DeepAgent 任务循环、TeamHarness 包装、iteration 边界的暂停与中止、Team Leader 会话恢复，以及 native_v2 的协议适配和父运行时快照。通用协议和构造约定见 [Harness 协议与 Provider 扩展](../D_20261109_1431_harness-protocol-and-providers/design.md)。异步工具生命周期沿用 [原生异步工具设计](../D_20260622_native-harness-async-tool-control-and-spill/design.md)。Team 外部成员的 Provider 会话与检查点由 [Team 外部 Harness 成员接入](../D_20261109_1431_external-harness-members/design.md#52-数据归属与恢复) 维护。SDK 端点重连及工作区迁移另有边界。

## 3. 设计约束、假设与待决问题

- [Agent Teams 架构](../../../architecture/agent-teams/architecture.md) 管理成员与协调。NativeHarness 拥有原生轮次及其可恢复边界，TeamHarness 提供团队侧封装。
- Assistant 工具调用与工具结果须保持配对。暂停只能落在可继续的 iteration 边界，运行中的工具不因暂停而被强制打断。
- 会话恢复依赖原宿主提供有效的构造配置和工作目录。快照只承诺范围内的数据与状态恢复。

## 4. 总体方案与设计取舍

```mermaid
flowchart LR
    A[Team 协调层] --> B[TeamHarness]
    C[协议宿主] --> D[native_v2 协议适配]
    B --> E[NativeHarness 任务循环]
    D --> E
    A --> F[Team 会话与 pending_resume]
    D --> G[协议检查点信封]
```

- **原生内核驱动完整任务链。** 一次输入可推进多轮任务。TeamHarness 消费原生状态与输出，StreamController 用于团队协调，不再单独编排内部任务轮次。
- **分开定义暂停与中止。** 暂停保存可续边界；中止结束当前执行，立即和优雅模式使用不同清理时机。精确边界依赖 inner iteration 的相位和快照，避免把单个 outer round 当成唯一中断单位。
- **两种宿主使用不同的持久化契约。** Team 已有会话 checkpoint，额外持久化待续标记即可。独立协议宿主需要自包含的版本化信封，以恢复原回合、已排队输入和关联标识。两条路径共用原生执行内核。

## 5. 详细设计

### 5.1 执行状态与接口

| 对象 | 职责 |
| --- | --- |
| [NativeHarness](../../../../../openjiuwen/agent_teams/harness/native_harness.py) | 驱动 DeepAgent 任务循环与原生轮次，管理活动输入、iteration 安全边界、暂停和中止。 |
| [TeamHarness](../../../../../openjiuwen/agent_teams/harness/team_harness.py) | 把原生状态和输出呈现给 Team，绑定成员会话和控制接口，重建时恢复既有上下文。 |
| [NativeHarnessProtocolAdapter](../../../../../openjiuwen/agent_teams/harness/protocol_adapter.py) | 用 native_v2 将原生任务链封装成协议 Turn，桥接状态、输出、交互和 checkpoint。 |

模型阶段暂停可以回退到安全边界。工具阶段暂停等待当前 iteration 收尾，再进入 PAUSED；立即中止走取消和回滚路径，优雅中止等待适当边界，结束后回到可接收新输入的状态。回滚维护原生上下文的一致性，已发生的外部工具副作用仍服从各工具的契约。NativeHarness 的 `completion_timeout` 表示慢轮次告警，设为 `None` 禁用该告警。

公开工厂的 `native` 保留裸 DeepAgent 适配路径，`native_v2` 使用完整 NativeHarness。后者将内部轮次、暂停和续跑映射到同一外部 Turn，通过同一输出通道排序输出和终态。

### 5.2 Team Leader 恢复

Team 的恢复触发、`pending_resume` 读写与清理由[Team 运行会话与生命周期 §5.2](../D_20261109_2248_runtime-lifecycle/design.md#52-暂停停止与-runner-收尾)维护。

**原生续轮接口。** `TeamHarness.resume(*, query=None)` 在当前运行周期有效时将调用转发给 `NativeHarness.resume(*, query=None)`。Harness 处于 `PAUSED` 时使用内存中的 `paused_query`，忽略调用方传入的 query。重建后的原生 Harness 处于 `IDLE` 时，传入非 `None` 的 query 才启动冷续轮，允许传入空字符串。TeamHarness 未启动当前周期时直接返回。运行中的原生监督器收到其他状态与 query 组合时只确认调用。两条路径的首个续轮都沿用已有上下文，不追加新的用户消息。query 保存在 `ActiveRound.original_query`，供后续任务计划续轮或符合条件的失败重试使用。公开 `native_v2` 的协议快照与恢复由 §5.3 独立维护。[原生执行](../../../../../openjiuwen/agent_teams/harness/native_harness.py) · [TeamHarness 接口](../../../../../openjiuwen/agent_teams/harness/team_harness.py)

**原设计说明**

1. Team 暂停协调层仅在 Leader 确实进入 PAUSED 时写入 team 会话的 `pending_resume`，保留发起该轮的 query。既有成员会话提交保留上下文和任务计划。
2. [协调层](../../../../../openjiuwen/agent_teams/agent/coordination/kernel.py) 在启动完成、会话和事件通道就绪后判定恢复。原运行时仍处于 PAUSED 时走内存原地续跑；运行时重建后，仅 Leader 可读取共享标记，并从已恢复的上下文进入续轮。
3. 续跑沿用已恢复的上下文，首次 continuation 不追加用户消息。原 query 保存在活动轮次上，供其后的任务计划续轮或失败重试使用。协调层在续跑调用返回后清理标记，无需等待整条任务链完成。普通 teammate 和外部成员不会消费 Leader 的冷恢复标记。

### 5.3 native_v2 协议快照与恢复

`NativeCheckpoint` 用版本化 JSON 信封承载身份、原生上下文和任务状态。暂停快照还包含原回合、排队输入及已累积的输出关联。适配器在暂停边界和任务链空闲时尝试保存快照，宿主也可显式导出。活动状态、仍有排队输入的空闲状态、正在运行的后台工具或未解决的交互会阻止导出新快照。快照送交宿主 sink 采用尽力写入，导出成功只表示得到信封。模型、端点和扩展配置由宿主重供。

`NEW` 忽略传入快照。`RESUME_IF_AVAILABLE` 无快照时启动新会话，提供快照时校验后恢复，非法快照会报错。`REQUIRE_RESUME` 还要求必须提供快照。校验包括 provider、宿主会话、agent、快照版本、原生会话和工作目录。

恢复后的 start 保持空闲，已保存的暂停回合等待显式 `resume()`。在此之前 `send()` 拒绝新输入；若 `resume()` 附带 query，必须与快照中的原 query 一致。恢复时按原 Turn 和消息关联续跑，再处理已保存的队列。运行中进程、异步工具、子代理及外部文件不随信封迁移。

`native_v2` 从宿主传入的 `HarnessContext.checkpoint` 恢复原生状态。对于已恢复的暂停 Turn，显式续跑时适配器从快照取原 query 调用原生 `resume()`，并沿用原 Turn 与输出关联。缺少暂停快照时，协议层会拒绝带 query 的 `resume()`。Team 的 `pending_resume` 由协调内核在团队会话中单独处理。 [协议适配器](../../../../../openjiuwen/agent_teams/harness/protocol_adapter.py)

## 6. 影响面与实施设计

| 实施单元 | 边界与依赖 |
| --- | --- |
| 执行内核与 Team 包装 | 验证任务续轮、输出顺序、iteration 停止和取消。 |
| Team 会话冷恢复 | 验证已有会话与 Leader 标记共同驱动续轮，隔离成员消费。 |
| 协议适配与快照 | 独立验证 native_v2 的回合、检查点、策略校验和恢复。 |

本次补记沿用既有 S 与协议版本，实际实施与验证结果由关联 F 维护。

## 7. 兼容与迁移

保留现有 TeamHarness 调用和公开 `native` 的构造行为。Team 会话标记与协议信封分别读取，恢复时按各自的身份和策略校验。依赖的工作目录与外部文件由宿主继续提供。

## 8. 验证设计与通过条件

| 验证 ID | 操作 | 通过条件 |
| --- | --- | --- |
| D-20261109-1431-native-harness-runtime-V-01 | 分别在模型阶段和工具阶段触发 pause 与 abort | 暂停保留可续边界，工具配对完整；中止按所选模式结束，后续可接受新输入。 |
| D-20261109-1431-native-harness-runtime-V-02 | Leader pause 后 stop/start，另以 teammate 读取同一个团队会话 | Leader 恢复任务上下文和续轮，成功后清理标记；teammate 不重放 Leader 输入。 |
| D-20261109-1431-native-harness-runtime-V-03 | 导出 paused/idle 快照并在新实例恢复，另测活动状态导出、跨身份快照和 query 不匹配 | 活动态拒绝导出，跨身份快照拒绝恢复。暂停快照在显式续跑前拒绝新输入，正确续跑保留原 Turn 和队列顺序。 |
| D-20261109-1431-native-harness-runtime-V-04 | 运行慢轮次并分别设置告警阈值和 None | 超过阈值时产出告警，原生轮次继续；None 禁用告警。 |

验证入口包括 [原生暂停用例](../../../../../tests/unit_tests/agent_teams/harness/test_pause.py)、[协议适配与快照用例](../../../../../tests/unit_tests/agent_teams/harness/test_protocol_adapter.py) 和 [状态转换用例](../../../../../tests/unit_tests/agent_teams/harness/test_state_transitions.py)。

## 9. 设计风险与已知限制

快照只覆盖父 NativeHarness 的上下文、任务状态及协议数据。工作区、正在运行的进程与有副作用的外部操作依赖宿主和执行组件各自的生命周期。

## 10. 按日期记录的评审与设计修订

| 日期 | 评审人 / 确认方 | 主题 | 结论 | 依据 |
| --- | --- | --- | --- | --- |
| 2026-11-09 | 用户（本会话） | 设计补记正文与已实现范围 | 确认正文并同意归档 | 按当前代码确认本设计覆盖的已实现范围。历史验证证据见关联 F。 |

## 11. 参考与交接

### 直接实施记录

- [F_27 NativeHarness 完整任务循环（F_20261107_1732_agent-teams-native-harness-task-loop）](../../../feature-impl/F_20260602_native-harness-task-loop.md)。落地原生任务循环、续轮与取消链。
- [F_28 TeamHarness 与 StreamController 接入（F_20261107_1732_agent-teams-native-harness-team-adoption）](../../../feature-impl/F_20260603_native-harness-team-adoption.md)。落地 Team 对原生执行状态与输出的包装和消费。
- [F_60 iteration 边界上的 pause、abort 和 resume（F_20261107_1732_agent-teams-native-harness-pause-abort-resume）](../../../feature-impl/F_20260709_native-harness-pause-abort-resume.md)。落地安全边界和进程内续跑。
- [F_61 Team Leader 跨 stop/start 冷恢复（F_20261107_1732_agent-teams-cold-resume-across-stop-start）](../../../feature-impl/F_20260709_cold-resume-across-stop-start.md)。落地 pending_resume 与既有会话恢复。
- [F_97 native_v2 公共协议适配（F_20261107_1732_agent-teams-native-harness-protocol-adapter）](../../../feature-impl/F_20260910_native-harness-protocol-adapter.md)。落地原生执行到外部 Turn 的映射和独立构造。

### 按章节与背景引用

- [F_98 NativeHarness checkpoint](../../../feature-impl/F_20260911_native-checkpoint-and-endpoint-recovery.md#nativeharness-checkpoint) 记录原生协议快照。原记录的 [fallback 原端点重连](../../../feature-impl/F_20260911_native-checkpoint-and-endpoint-recovery.md#fallback-原端点重连) 已独立归 [SDK 可靠性设计](../D_20260821_third-party-agent-reliability/design.md)。
- [F_80 Task-loop timeout contract](../../../feature-impl/F_20260813_task-loop-timeout-contract.md#决策) 用于区分普通 DeepAgent 的硬超时与 NativeHarness 的慢轮次告警，仅作为背景。

### 实施归属补充

- [F_98 NativeHarness 协议快照与冷恢复](../../../feature-impl/F_20260911_native-checkpoint-and-endpoint-recovery.md)。覆盖 `native_v2` 快照、原 Turn 续跑和队列恢复。

当前实现入口 [protocol_adapter.py](../../../../../openjiuwen/agent_teams/harness/protocol_adapter.py)。

### 关联设计补充

- [DeepAgent 执行收尾与结果交付](../D_20261113_0933_deep-agent-completion/design.md)。
- [Harness 声明式装配与可选 Rail](../D_20261113_0933_agent-assembly/design.md)。

<a id="related-bugfix-records"></a>
## 相关修复记录

以下 B 仅关联各条列明的现有机制修复，独立于直接实施 F 清单；不改变 F/P 归属、设计生命周期或历史审批与验证结论。

- [NativeHarness 中断结果输出前未持久化恢复状态](../../../bugfix/agent_teams/B_02_native-harness-interrupt-checkpoint-before-output.md)（B_20261107_1702_agent-teams-native-harness-interrupt-checkpoint-before-output）：已绑定 Session 时，原生 agent interrupt 的检查点保存先于交互卡片输出。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../feature-impl/F_20260911_external-sdk-reliability_primary-endpoint-reconnect.md#fallback-原端点重连`
- `../../../bugfix/B_20261012_native-harness-interrupt-checkpoint-before-output.md#bugfix-design-association`


### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_98_native-checkpoint-and-endpoint-recovery.md · NativeHarness checkpoint](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/.agents/agent-docs/features/agent_teams/F_98_native-checkpoint-and-endpoint-recovery.md#nativeharness-checkpoint)。
