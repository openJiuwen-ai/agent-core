---
id: D-20261110-0034-inbound-rendering
type: D
title: Team 入站消息渲染与时间语义
slug: inbound-rendering
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-10'
updated: '2026-11-13'
archived-date: '2026-11-10'
domain: messaging
modules:
- agent-teams
tags: [inbound-rendering, xml, time-anchor]
scope: Agent Teams 入站消息和框架事件的渲染、附注、时间语义及进程内输入消费
supersedes: D-20261110-0110-input-batching
related:
- D-20261109-1717-autonomous-task-board
- D-20261109-2328-message-delivery
- D-20261110-0005-member-context
- D-20261109-1458-hitt-human-members
files: []
path_topic: inbound-rendering
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team 入站消息渲染与时间语义

## 1. 设计定位与阅读说明

成员一次模型调用可能读到多条邮箱消息、框架事件和团队上下文。渲染层用结构标记区分消息来源和附注归属，并让模型在重读历史时仍能判断消息的时间。本设计按当前代码描述各入口的渲染规则，以及进程内输入如何准入、合批和消费。

## 2. 背景、目标与范围

平铺文本容易把发件人的正文和框架加的回复提示混在一起。把附注放在消息块之后也有歧义，尤其在多个块拼接时。另一个问题是入站时渲染的相对时间会随历史重读而失真。设计目标是让原生推送和外部收件箱共享可识别的消息结构，让绝对发送时间和本次输入的时钟分别可见。

范围从已选定的消息或框架事件进入渲染层开始。收件校验、写入、通知与已读见[消息投递 D](../D_20261109_2328_message-delivery/design.md)，身份、名册状态和 `team.context` 投递见[成员身份与上下文 D](../D_20261110_0005_member-context/design.md)，控制者通道与人类角色权限见 [HITT D](../D_20261109_1458_hitt-human-members/design.md)。进程内成员挂载 `TeamPolicyRail` 时，批次准入和 steering 配额按 §5.4、§5.5 生效。外部成员的批次消费由各自运行时负责。看板生成、唤醒和交接见[自主模式任务板与唤醒 D](../D_20261109_1717_autonomous-task-board/design.md)。

## 3. 设计约束、假设与待决问题

- 以消息记录提供发件人、消息 ID、单播或广播类型和发送时间。投递时展开的框架模板沿用同一消息封装，由入口提供展开后的正文。
- XML 块供模型阅读。调用方负责提供业务语义和正文，渲染器负责属性、正文转义和附注位置。渲染层不更新消息记录或已读状态。
- 架构和现行契约见 [Agent Teams 概览](../../../architecture/agent-teams/overview.md)、[架构](../../../architecture/agent-teams/architecture.md)、[Prompts & Rails S 的入站标签约定](../../../specs/agent_teams/S_09_prompts-and-rails.md#入站-xml-标签结构)及[顶层工具 S](../../../specs/agent_teams/S_16_top-level-utilities.md)。沿用现有入口和数据字段。

## 4. 总体方案与设计取舍

| 决策 | 方案与依据 |
| --- | --- |
| 共用消息结构 | 进程内普通邮箱渲染路径和外部收件箱共用 XML 渲染器，各自按角色和消息种类提供正文及附注。 |
| 附注随父块 | 框架提示放在所修饰的块里，批次拼接时仍能按父子关系定位。早期平级附注的沿革见 F_72。 |
| 分离发送时间与参考时钟 | 历史消息保留发送时刻，普通输入与含消息的读箱结果分别提供各自生成时的参考时钟。看板等快照仍按当次渲染计算相对时间。 |
| 保留输入边界 | rail 先处理未拼接的输入条目。看板是覆盖式快照，非 Leader 可删除同批旧快照。协作消息按出队配额依次消费。 |

## 5. 详细设计

### 5.1 入站块与附注

`render_inbound()` 为邮箱消息输出 `<team-inbound>`，属性为 `from`、`message_id`、`type` 和 `time`，`type` 使用 `direct` 或 `broadcast`。非人类代理收到的普通消息携带 `reply-hint`，框架模板消息省略该提示。发给人类代理的通知优先走人类角色分支，设置 `for="controller"` 并使用 `hitt-silence`。控制者直接输入用 `render_controller_input()`，标明 `from="controller"` 和 `type="direct"`，这一入口没有邮箱消息 ID 或发送时间。 [进程内消息处理](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/message.py) · [外部消息渲染](../../../../../openjiuwen/agent_teams/external/format.py) · [控制者输入](../../../../../openjiuwen/agent_teams/interaction/human_agent_inbox.py)

原生 bridge 有专用输入组合路径。有 bridge 配置时，组合器把原消息和远端执行结果放入专用文本，消息头沿用绝对发送时间。缺少 bridge 配置时，消息处理器回到普通邮箱 XML 渲染。 [Bridge 入站组合](../../../../../openjiuwen/agent_teams/agent/bridge_inbound_compose.py)

`render_event()` 用 `<team-event kind="…">` 表达框架事件，例如任务看板，调用方可补充 `task_id` 或控制者标记。普通消息正文和框架事件正文分别留在对应的块内。只有同时提供附注类型与正文时才生成 `<team-note>`，它是父块最后一个子元素。消息和事件正文、附注正文转义 `&`、`<` 和 `>`，保留引号。属性值还转义单双引号。`<team-context>` 与自闭合的 `<team-clock>` 各自作为平级块，附注只随 `<team-inbound>` 或 `<team-event>` 输出。 [XML 渲染器](../../../../../openjiuwen/agent_teams/inbound_render.py)

### 5.2 时间语义与接入路径

发送时间取消息记录的 `timestamp`。原生和外部邮箱路径都用 `format_absolute_time()` 生成带本地时区偏移的绝对时间，缺失值使用本地化的未知时间文案。任务看板条目、任务查询和停滞提醒等按次生成的正文使用 `format_time_context()`，以调用方提供的 `now_ms` 计算相对时间。看板条目以任务的 `updated_at` 为时间源。相对文案表示当次渲染的时效，再次生成时重新计算，旧快照重读时保留原文。 [时间格式化](../../../../../openjiuwen/agent_teams/timefmt.py) · [任务查询](../../../../../openjiuwen/agent_teams/tools/tool_task.py) · [停滞提醒](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/stale_task.py)

| 入口 | `<team-clock now="…"/>` 的生成时机 |
| --- | --- |
| 原生 `TeamPolicyRail.on_user_message` | 裁剪被覆盖的看板后，对仍有条目的输入批前置一个时钟。随后可能再前置任务通知或回退的团队上下文。 |
| `CliRuntimeBase.send()` | 普通发送时在正文前加时钟，待投递团队状态可放在时钟之前。 |
| `ExternalHarnessMemberRuntime.send()` | 普通发送在交给 adapter 前补入时钟，有发送回执且启用轨迹记录时，将时钟作为独立输入片段记录。交互应答 `InteractiveInput` 直接交给 adapter。 |
| `ExternalTeamClient.read_inbox()` | 有邮箱消息时先输出时钟，再输出消息和可用看板。只返回看板或空结果时无时钟。 |

时钟锚点记录本次输入或本次读箱时刻。之后读取历史时使用适用的最新锚点理解消息时效，已有消息和旧锚点保留原值。单独发送团队上下文的公告直接走各自发送入口，跳过普通输入加时钟的逻辑。 [原生输入钩子](../../../../../openjiuwen/agent_teams/rails/team_policy_rail.py) · [CLI 发送](../../../../../openjiuwen/agent_teams/external/runtime.py) · [外部 Harness 发送](../../../../../openjiuwen/agent_teams/external/member_runtime.py) · [外部收件箱](../../../../../openjiuwen/agent_teams/external/client.py)

### 5.3 提示词说明

`build_team_static_sections()` 装配入站标签说明，外部成员的系统提示词复用该入口。原生 Leader 的团队准则走现有渐进披露或框架建队准则路径，标签说明的可见时机随准则的投递时机。F_51 记录的 `attachment_notice` 开关属于历史装配方式。现行标签约定由 Prompts & Rails S 维护。 [角色准则与标签装配](../../../../../openjiuwen/agent_teams/prompts/sections.py) · [Leader 准则路径](../../../../../openjiuwen/agent_teams/rails/team_policy_rail.py)

### 5.4 批次准入与看板去重

`TaskBoardHandler` 用 `use_steer=False` 投递普通看板巡视。`TeamAgent.deliver_input()` 将其传给 `harness.send(immediate=False)`。NativeHarness 空闲时可直接开轮，运行中则进入待处理队列。轮末进入后续消费分支时，优先处理这个待处理队列。每批合并从队首起连续且运行上下文相同的字符串，遇到上下文变化或非字符串条目即停止。非字符串队首单独处理。该队列为空时，`_drain_pending_follow_ups()` 将 loop controller 的 follow-up 并入会话中已等待的 follow-up，再作为下一轮批次。 [看板投递](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/task_board.py) · [成员输入入口](../../../../../openjiuwen/agent_teams/agent/team_agent.py) · [NativeHarness 队列](../../../../../openjiuwen/agent_teams/harness/native_harness.py)

批量 query 经 `InputEvent` 以多个文本 frame 保留条目。task-loop 生成拼接后的任务描述，并在有多条非空文本且迭代 rail 保持 query 原值时，将原列表作为 `_input_parts` 传给 ReAct。query 被改写时，ReAct 按改写后的输入准入。`ReActAgent._admit_user_message()` 对待写入的 `UserMessageInputs.parts` 触发 `ON_USER_MESSAGE`。同一准入入口也处理已经取出的 steering 批次，两种输入均适用本节的去重规则。回调返回后，有剩余条目时才拼接并写入一条 `UserMessage`。steering 标记位于拼接正文之前。 [输入事件](../../../../../openjiuwen/core/controller/schema/event.py) · [Task-loop 执行入口](../../../../../openjiuwen/harness/task_loop/task_loop_event_executor.py) · [ReAct 准入](../../../../../openjiuwen/core/single_agent/agents/react_agent.py)

#### 快照去重与角色边界

`TeamPolicyRail.on_user_message()` 在添加时钟和折入团队上下文前调用 `_drop_superseded()`。非 Leader 在当前批次中按快照 kind 保留最后一个匹配条目。白名单只有 `task-board`，独立条目中的内嵌 `<team-note>` 随所属看板一起保留或裁剪。名册增量、单任务提醒、完成提示和普通消息不属于快照白名单，保留原顺序。去重仅作用于本批尚未写入历史的条目。Leader 保留全序列，以便观察团队未完成任务的变化。时钟在裁剪之后加入，顺序见 §5.2。 [Team Policy Rail](../../../../../openjiuwen/agent_teams/rails/team_policy_rail.py) · [快照分类](../../../../../openjiuwen/agent_teams/inbound_render.py)

`snapshot_kind_of()` 去除首尾空白后只检查白名单对应的开头和 `</team-event>` 结尾。这个轻量判定依赖生产者将一个快照作为一个条目投递。调用方应继续拆开独立事件，避免把多段事件拼成一个可能匹配的条目。

### 5.5 steering 出队配额与运行上下文

ReAct 在正常迭代出队前检查 steering 队列和缓冲区。有待处理条目时触发 `BEFORE_STEERING_DRAIN`，传入 `SteeringDrainInputs`，其中 `pending` 合计队列和缓冲区条数，`limit` 供 rail 设置。DeepAgent 将此事件和 `ON_USER_MESSAGE` 都路由到内层 ReAct。取队列前以回调结束时的 `limit` 为准，余量留在原位置，避免把先到条目回塞到队尾。取出的条目再按 §5.4 准入。`TeamAgentSpec.steer_batch_size` 默认 2，要求正整数，由成员装配传给 TeamPolicyRail。非 Leader 由 TeamPolicyRail 写入该值，Leader 跳过此项。队列非空时底层将数值配额至少取 1，`None` 表示无条数上限。 [回调与出队](../../../../../openjiuwen/core/single_agent/rail/base.py) · [DeepAgent 事件路由](../../../../../openjiuwen/harness/deep_agent.py) · [团队配置](../../../../../openjiuwen/agent_teams/schema/blueprint.py) · [成员装配](../../../../../openjiuwen/agent_teams/agent/agent_configurator.py)

出队按 FIFO 取连续条目。普通字符串与 `SteeringInput` 分批，连续 `SteeringInput` 也要求 `run_context` 相同。遇到下一段时，队首探测到的条目暂存在缓冲区，优先用于下次出队。`SteeringInput` 批次将回调上下文的 `run_context` 更新为本批值，普通字符串批次不改写该值。上下文分批对 Leader 同样生效，实际条数可以小于配置配额。超过配额的条目仍在队列内，正常 ReAct 迭代检查到还有 steering 时继续消费，受该轮既有终止与迭代上限约束。 [出队与缓冲区](../../../../../openjiuwen/core/single_agent/rail/base.py) · [ReAct 迭代](../../../../../openjiuwen/core/single_agent/agents/react_agent.py)

## 6. 影响面与实施设计

| 实施单元 | 责任 | 验证入口 |
| --- | --- | --- |
| 共用 XML 和附注 | 原生处理器与外部格式化入口使用同一渲染器，保留各入口的角色和模板分支。 | V-01、V-02 |
| 发送时间和参考时钟 | 时间工具区分绝对时间与快照相对时间，接入层在各自消费入口加时钟。 | V-03、V-04 |
| 标签说明 | 原生与外部角色规则使用同一标签说明，Leader 沿用现有披露时机。 | V-05 |
| 条目准入和看板去重 | NativeHarness、TaskLoop、ReAct 保留批次条目，TeamPolicyRail 在写入历史前执行角色规则。 | V-06、V-07 |
| steering 出队 | ReAct 在取队列前执行钩子，TeamPolicyRail 提供配额，底层按 FIFO 和运行上下文拆批。 | V-08、V-09 |

## 7. 兼容与迁移

历史 F 保留当时的实现与验证证据。平级附注、入站 `time` 内的相对差，以及 `attachment_notice` 门控按各自记录阅读。现行输出以代码和 S 为准，已有历史消息保留其记录时的形式。F_71 记录平级附注时期的处理，当前随看板嵌套的附注随父块保留或裁剪。F_78 记录配额钩子，现行出队另按运行上下文拆批。

## 8. 验证设计与通过条件

| 编号 | 操作与通过条件 | 验证入口 |
| --- | --- | --- |
| V-01 | 将含 XML 特殊字符的普通消息、框架消息和人类代理通知送入两条渲染路径。核对原文转义、属性值、角色提示和模板分支。 | [原生消息渲染用例](../../../../../tests/unit_tests/agent_teams/test_message_handler_render.py) · [外部格式化用例](../../../../../tests/unit_tests/agent_teams/external/test_format.py) |
| V-02 | 拼接带回复提示和公告附注的不同块。检查附注各自嵌在父块末尾，缺少类型或正文时不生成附注。 | [入站结构用例](../../../../../tests/unit_tests/agent_teams/test_inbound_render.py) |
| V-03 | 验证已知和缺失的发送时间，区分绝对格式与相对格式。以两个不同参考时刻渲染看板，验证相对时间变化而消息发送时间稳定。 | [时间格式用例](../../../../../tests/unit_tests/agent_teams/test_timefmt.py) · [外部格式化用例](../../../../../tests/unit_tests/agent_teams/external/test_format.py) |
| V-04 | 检查原生输入批、外部普通发送、交互应答以及含消息和仅含看板的读箱结果。按 §5.2 核对锚点生成条件和顺序。 | [原生 Rail 用例](../../../../../tests/unit_tests/agent_teams/test_team_policy_rail.py) · [CLI 运行时用例](../../../../../tests/unit_tests/agent_teams/external/test_cli_runtime_team_context.py) · [外部 Harness 用例](../../../../../tests/unit_tests/agent_teams/external/test_member_runtime.py) · [读箱用例](../../../../../tests/unit_tests/agent_teams/external/test_client.py) |
| V-05 | 核对原生静态准则与外部系统提示词的入站标签说明，检查 Leader 的披露边界。 | [原生 Rail 用例](../../../../../tests/unit_tests/agent_teams/test_team_policy_rail.py) |
| V-06 | 对多条输入触发准入回调，检查回调收到可编辑列表，历史只写入回调处理后的正文，steering 前缀保持在正文之前。 | [入站回调用例](../../../../../tests/unit_tests/core/single_agent/rail/test_on_user_message.py) · [NativeHarness 合批用例](../../../../../tests/unit_tests/agent_teams/harness/test_state_transitions.py) |
| V-07 | 同批送入多份看板、内嵌附注、消息与增量事件。非 Leader 只丢弃被覆盖的看板及其附注，Leader 保留全部看板。 | [快照用例](../../../../../tests/unit_tests/agent_teams/test_inbound_render.py) · [Team Policy Rail 用例](../../../../../tests/unit_tests/agent_teams/test_team_policy_rail.py) |
| V-08 | 覆盖空队列、默认配额、自定义配额与 Leader 豁免。检查在出队前取最终 `limit`，余量保持顺序，数值配额最低推进一条。 | [steering 回调用例](../../../../../tests/unit_tests/core/single_agent/rail/test_before_steering_drain.py) · [团队配置用例](../../../../../tests/unit_tests/agent_teams/test_dispatch_choice.py) |
| V-09 | 给 steering 队列交错输入普通文本和不同 `run_context` 的条目。无条数上限时也应拆批，下一批从前一批留下的队首继续。 | [运行上下文拆批用例](../../../../../tests/unit_tests/core/single_agent/rail/test_before_steering_drain.py) |

## 9. 设计风险与已知限制

写入历史的相对时间文案不会随重读更新，因此邮箱消息的 `time` 只记录绝对发送时间。模型判断时效依赖当前可见的时钟锚点。读箱只返回看板、运行时转交交互应答、或会话中只有旧历史时，不能假定存在新锚点。XML 层级能表达附注归属，模型如何响应仍取决于当前角色准则和工具权限。

去重只看当前准入批次，不能跨上下文批次或跨历史合并看板。添加新的可去重事件前，需要确认它是独立的全量快照，后续同 kind 条目可以完整替代前一条。steering 配额以输入条数计算，单条很长时仍可能占用较多上下文。

## 10. 按日期记录的评审与设计修订

草案按本次确认的补建范围整理。

- 2026-11-10，本会话用户确认设计正文，按当前代码已实现的范围归档。实施与历史验证依据见第 11 节。

- 2026-11-13，按本会话确认并入输入批次与消费配额，原设计和验证条件仍可从历史 D 查阅。

## 11. 参考与交接

直接实施记录和历史验证证据

- [F_24 时间感知](../../../features/agent_teams/F_24_agent-time-awareness.md)记录时间格式工具和展示的演进。
- [F_51 外部 CLI 入站 XML](../../../features/agent_teams/F_51_external-cli-inbound-xml-and-tag-notice-relocation.md)记录外部入口复用 XML 渲染和标签说明装配。
- [F_72 附注嵌套](../../../features/agent_teams/F_72_nested-team-note-inside-annotated-block.md)记录附注层级和相关提示词契约。

- [F_71 输入批次钩子与看板去重](../../../features/agent_teams/F_71_input-batch-hook-and-superseded-board-drop.md)记录 follow-up 输入传递、看板分类和角色差异。
- [F_78 steering 消费配额](../../../features/agent_teams/F_78_steering-batch-quota-hook.md)记录取队列前的配额钩子、默认配额和余量顺序。
- [原 Team 输入批次与消费配额 D](../D_20261110_0110_input-batching/design.md)保留合并前的正文、设计取舍和验证条件。

章节背景

- [F_46「机制 B」](../../../features/agent_teams/F_46_info-layering-attachment-and-inbound-xml.md#机制-b入站消息-xml-化全量)说明入站 XML 的最初做法。
- [B_04「决策」中绝对发送时间与当前时间锚点两项](../../../bugfix/agent_teams/B_04_inbound-relative-time-and-mailbox-order.md#决策)说明为何历史消息保留绝对时间，以及各入口如何提供时钟。

后续调整 XML 结构、附注、时间格式或输入消费策略时，按第 6 节的责任和第 8 节的通过条件验证。实际执行证据留在相应 F 或 B。

### 实施归属补充

- [F_46 Team 入站消息 XML 渲染](../../../features/agent_teams/F_46_info-layering-attachment-and-inbound-xml.md)。记录机制 B，覆盖 `render_inbound` 和附注渲染。

当前实现入口 [inbound_render.py](../../../../../openjiuwen/agent_teams/inbound_render.py)。


### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_46_info-layering-attachment-and-inbound-xml.md · 元信息](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/.agents/agent-docs/features/agent_teams/F_46_info-layering-attachment-and-inbound-xml.md#%E5%85%83%E4%BF%A1%E6%81%AF)。
