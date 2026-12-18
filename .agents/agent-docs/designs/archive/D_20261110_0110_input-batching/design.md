---
id: D-20261110-0110-input-batching
type: D
title: Team 输入批次与消费配额
slug: input-batching
status: superseded
stage: archive
author: henry hu
reviewers: []
created: '2026-11-10'
updated: '2026-11-13'
archived-date: '2026-11-10'
domain: scheduler
modules:
- agent-teams
tags: [input-batching, task-board, steering]
scope: Agent Teams 进程内成员的待消费输入、任务看板快照去重、steering 配额与运行上下文边界
superseded-by: D-20261110-0034-inbound-rendering
related:
- D-20261109-1717-autonomous-task-board
- D-20261110-0034-inbound-rendering
files: []
path_topic: input-batching
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team 输入批次与消费配额

> 2026-11-13，现行设计已并入[批次准入与看板去重](../D_20261110_0034_inbound-rendering/design.md#54-批次准入与看板去重)及[steering 出队配额](../D_20261110_0034_inbound-rendering/design.md#55-steering-出队配额与运行上下文)。下文保留合并前的设计与验证条件。

## 1. 设计定位与阅读说明

成员运行中可能积压看板巡视和协作消息。处理旧看板与消费协作消息需要两种规则。看板是覆盖式快照，可以在写入历史之前裁剪同批旧条目。协作消息各有内容，steering 配额控制每次取多少条，余量按原顺序留待后续消费。

## 2. 背景、目标与范围

设计从输入交给进程内成员开始，到本批内容写入模型会话为止。它维护待处理条目的边界、看板裁剪和 steering 消费，对挂载 `TeamPolicyRail` 的进程内 ReAct 路径生效。两项 Team 策略按角色判断，适用路径不随自主或调度模式切换。外部成员由各自运行时和 provider 负责批次消费。

看板何时产生、唤醒谁、何时自催及如何交接见[自主模式任务板与唤醒 D](../D_20261109_1717_autonomous-task-board/design.md)。入站 XML、附注位置与时钟语义见[入站消息渲染与时间语义 D](../D_20261110_0034_inbound-rendering/design.md)。

## 3. 设计约束、假设与待决问题

- 各输入队列分别保序。一个独立看板快照占一个输入条目，其他事件或消息各自投递。
- NativeHarness 与 ReAct 提供组批和回调边界。TeamPolicyRail 决定团队角色下的快照策略和 steering 数量，输入的运行上下文边界由底层取队列逻辑维护。
- 架构与现行契约见 [Agent Teams 概览](../../../architecture/agent-teams/overview.md)、[架构](../../../architecture/agent-teams/architecture.md)及 [Prompts & Rails S 的输入批次配额](../../../specs/agent_teams/S_09_prompts-and-rails.md#输入批次配额)。沿用现有队列与回调。

## 4. 总体方案与设计取舍

| 决策 | 方案与依据 |
| --- | --- |
| 保留待写入的条目边界 | 将未拼接的输入列表交给 rail。待本批策略完成后合并成一条历史消息，避免从拼接后的正文反推边界。 |
| 同批覆盖式快照去重 | 普通成员看板描述当下可处理的工作，保留最后一份即可。Leader 需要比较相邻看板，保留序列。 |
| 在取出前设置 steering 配额 | 协作消息有独立语义，超过本次配额的条目留在原位置。先取出再回塞队尾会让新到条目越过旧条目。 |
| 在运行上下文边界拆批 | 连续输入只有满足当前消费路径的上下文条件才合批。Team 配额与这一约束分别生效。 |

## 5. 详细设计

### 5.1 看板 follow-up 与入模批次

`TaskBoardHandler` 用 `use_steer=False` 投递普通看板巡视。`TeamAgent.deliver_input()` 将其传给 `harness.send(immediate=False)`。NativeHarness 空闲时可直接开轮，运行中则进入待处理队列。轮末进入后续消费分支时，优先处理这个待处理队列。每批合并从队首起连续且运行上下文相同的字符串，遇到上下文变化或非字符串条目即停止。非字符串队首单独处理。该队列为空时，`_drain_pending_follow_ups()` 将 loop controller 的 follow-up 并入会话中已等待的 follow-up，再作为下一轮批次。 [看板投递](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/task_board.py) · [成员输入入口](../../../../../openjiuwen/agent_teams/agent/team_agent.py) · [NativeHarness 队列](../../../../../openjiuwen/agent_teams/harness/native_harness.py)

批量 query 经 `InputEvent` 以多个文本 frame 保留条目。task-loop 生成拼接后的任务描述，并在有多条非空文本且迭代 rail 保持 query 原值时，将原列表作为 `_input_parts` 传给 ReAct。query 被改写时，ReAct 按改写后的输入准入。`ReActAgent._admit_user_message()` 对待写入的 `UserMessageInputs.parts` 触发 `ON_USER_MESSAGE`。这一入口也接收取出的 steering 批次，去重不按 source 开关。回调返回后，有剩余条目时才拼接并写入一条 `UserMessage`。steering 标记位于拼接正文之前。 [输入事件](../../../../../openjiuwen/core/controller/schema/event.py) · [Task-loop 执行入口](../../../../../openjiuwen/harness/task_loop/task_loop_event_executor.py) · [ReAct 准入](../../../../../openjiuwen/core/single_agent/agents/react_agent.py)

### 5.2 快照去重与角色边界

`TeamPolicyRail.on_user_message()` 在添加时钟和折入团队上下文前调用 `_drop_superseded()`。非 Leader 在当前批次中按快照 kind 保留最后一个匹配条目。白名单只有 `task-board`，独立条目中的内嵌 `<team-note>` 随所属看板一起保留或裁剪。名册增量、单任务提醒、完成提示和普通消息不属于快照白名单，保留原顺序。已写入历史的消息由原路径维护。Leader 跳过裁剪，继续读取团队未完成任务的连续变化。 [Team Policy Rail](../../../../../openjiuwen/agent_teams/rails/team_policy_rail.py) · [快照分类](../../../../../openjiuwen/agent_teams/inbound_render.py)

`snapshot_kind_of()` 去除首尾空白后只检查白名单对应的开头和 `</team-event>` 结尾。这依赖生产者将一个快照作为一个条目投递。调用方应继续拆开独立事件，避免把多段事件拼成一个可能匹配的条目。

### 5.3 steering 配额与运行上下文

ReAct 在正常迭代出队前检查 steering 队列和缓冲区。有待处理条目时触发 `BEFORE_STEERING_DRAIN`，传入 `SteeringDrainInputs`，其中 `pending` 合计队列和缓冲区条数，`limit` 供 rail 设置。DeepAgent 将此事件和 `ON_USER_MESSAGE` 都路由到内层 ReAct。最终配额以回调结束时的 `limit` 为准。`TeamAgentSpec.steer_batch_size` 默认 2，要求正整数，由成员装配传给 TeamPolicyRail。非 Leader 由 TeamPolicyRail 写入该值，Leader 跳过此项。队列非空时底层将数值配额至少取 1，`None` 表示无条数上限。 [回调与出队](../../../../../openjiuwen/core/single_agent/rail/base.py) · [DeepAgent 事件路由](../../../../../openjiuwen/harness/deep_agent.py) · [团队配置](../../../../../openjiuwen/agent_teams/schema/blueprint.py) · [成员装配](../../../../../openjiuwen/agent_teams/agent/agent_configurator.py)

出队按 FIFO 取连续条目。普通字符串与 `SteeringInput` 分批，连续 `SteeringInput` 也要求 `run_context` 相同。遇到下一段时，队首探测到的条目暂存在缓冲区，优先用于下次出队。`SteeringInput` 批次将回调上下文的 `run_context` 更新为本批值，普通字符串批次不改写该值。上下文分批对 Leader 同样生效，实际条数可以小于配置配额。超过配额的条目仍在队列内，正常 ReAct 迭代检查到还有 steering 时继续消费，受该轮既有终止与迭代上限约束。 [出队与缓冲区](../../../../../openjiuwen/core/single_agent/rail/base.py) · [ReAct 迭代](../../../../../openjiuwen/core/single_agent/agents/react_agent.py)

## 6. 影响面与实施设计

| 实施单元 | 责任 | 验证入口 |
| --- | --- | --- |
| 输入条目传递与准入 | NativeHarness 和 task-loop 保留本批条目边界，ReAct 在写入历史前触发回调。 | V-01 |
| 看板与附注裁剪 | TeamPolicyRail 按角色决定是否裁剪，快照分类器只识别白名单形态。 | V-02 |
| steering 配额与上下文 | ReAct 调用队列消费前钩子，TeamPolicyRail 提供数值策略，底层按 FIFO 和上下文取条目。 | V-03、V-04 |

## 7. 兼容与迁移

F_71 保留附注曾是平级块时的处理和后续补记。当前附注嵌入父块，一个带内嵌附注的独立看板仍可参与去重。F_78 的历史配额记录继续说明数量限制，现行底层另按运行上下文拆批。

## 8. 验证设计与通过条件

| 编号 | 操作与通过条件 | 验证入口 |
| --- | --- | --- |
| V-01 | 对多条输入触发准入回调，检查回调收到可编辑列表，历史只写入回调处理后的正文，steering 前缀保持在正文之前。 | [入站回调用例](../../../../../tests/unit_tests/core/single_agent/rail/test_on_user_message.py) · [NativeHarness 合批用例](../../../../../tests/unit_tests/agent_teams/harness/test_state_transitions.py) |
| V-02 | 同批送入多份看板、内嵌附注、消息与增量事件。非 Leader 只丢弃被覆盖的看板及其附注，Leader 保留全部看板。 | [快照用例](../../../../../tests/unit_tests/agent_teams/test_inbound_render.py) · [Team Policy Rail 用例](../../../../../tests/unit_tests/agent_teams/test_team_policy_rail.py) |
| V-03 | 覆盖空队列、默认配额、自定义配额与 Leader 豁免。检查在出队前取最终 `limit`，余量保持顺序，数值配额最低推进一条。 | [steering 回调用例](../../../../../tests/unit_tests/core/single_agent/rail/test_before_steering_drain.py) · [团队配置用例](../../../../../tests/unit_tests/agent_teams/test_dispatch_choice.py) |
| V-04 | 给 steering 队列交错输入普通文本和不同 `run_context` 的条目。无条数上限时也应拆批，下一批从前一批留下的队首继续。 | [运行上下文拆批用例](../../../../../tests/unit_tests/core/single_agent/rail/test_before_steering_drain.py) |

## 9. 设计风险与已知限制

去重只看当前准入批次，不能跨上下文批次或跨历史合并看板。添加新的可去重事件前，需要确认它是独立的全量快照，后续同 kind 条目可以完整替代前一条。steering 配额以输入条数计算，单条很长时仍可能占用较多上下文。

## 10. 按日期记录的评审与设计修订

草案按本次确认的补建范围整理。

- 2026-11-10，本会话用户确认设计正文，按当前代码已实现的范围归档。实施与历史验证依据见第 11 节。

## 11. 参考与交接

- [F_71 输入批次钩子与看板去重](../../../features/agent_teams/F_71_input-batch-hook-and-superseded-board-drop.md)记录 follow-up 输入传递、看板分类和角色差异。
- [F_78 steering 消费配额](../../../features/agent_teams/F_78_steering-batch-quota-hook.md)记录取队列前的配额钩子、默认配额和余量顺序。

后续调整队列策略、角色豁免或快照分类时，按第 6 节的责任与第 8 节的通过条件验证。实际执行证据留在实施记录。
