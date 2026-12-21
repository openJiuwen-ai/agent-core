---
id: D-20261109-2328-message-delivery
type: D
title: Team 消息投递契约
slug: message-delivery
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-09'
updated: '2026-11-09'
archived-date: '2026-11-09'
domain: messaging
modules:
- agent-teams
tags: [team-messaging, recipients, delivery]
scope: Agent Teams 的 send_message 工具参数校验、单播多播广播分派和正文上限
related:
- SDD-0015
files: []
path_topic: message-delivery
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
related_sources:
- id: swarmchat_design
  path: ../SSD-0012-swarmchat-design/swarmchat_design.md
---

# Team 消息投递契约

## 1. 设计定位与阅读说明

成员用 `send_message` 发送协作消息。工具需要明确区分目标是某个成员、若干成员还是全员，并在写入前拦下不符合契约的收件参数和过长正文。本文按当前代码整理工具调用、持久化和结果反馈。实际实施及验证记录见第 11 节。

## 2. 背景、目标与范围

单播、多播和广播使用不同的写入与通知路径。调用方应能从参数直接看出请求意图，从工具结果知道哪些目标可重试。短消息用于指令、问答、结论或摘要。需要反复查阅的大段产物通过共享文件交接，消息携带路径和摘要。

范围包括 `send_message` 的正文校验、收件结构、投递原语和失败反馈。调度模式的互发权限与任务完成交接由[任务图调度 D](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md)维护。宿主定向输入的名册匹配及折回见 §5.5。[群聊 D](../SSD-0012-swarmchat-design/swarmchat_design.md) 维护公开发言和显式 `mentions` 的入口。

## 3. 设计约束、假设与待决问题

- 工具工厂按角色和调度配置装配消息工具。输入校验在实际工具调用路径生效，直接调用 `invoke` 也经过正文和收件分派检查。现行契约见[团队工具 S](../../../specs/agent_teams/S_08_team-tools-contract.md)和[协调协议 S](../../../specs/agent_teams/S_03_coordination-protocol.md)。
- 消息记录以会话数据库为准，事件在记录写入后通知消费者。收件人列表来自团队名册和显式参数。
- 相关模块职责见 [Agent Teams 概览](../../../architecture/agent-teams/overview.md)和[架构](../../../architecture/agent-teams/architecture.md)。本范围沿用现有工具和存储格式，无额外待决接口。

## 4. 总体方案与设计取舍

| 环节 | 责任 | 输出 |
| --- | --- | --- |
| 工具入口 | 对正文和摘要去首尾空白，校验正文非空且长度合规。 | 通过后分派，失败时返回可执行的修正提示。 |
| 收件分派 | 按工具形态校验 `to` 或 `targets`，选择单播、广播或多播。 | 送入对应的写入原语，覆盖全员的多播提示改用广播。 |
| 消息管理器 | 持久化定向或广播消息，在写入后发布通知。 | 工具反馈写入结果，多播可区分已写入目标和失败目标。 |

- **单播和多播分用两个字段。** 旧数组形态通过错误提示迁移，避免用同一字段猜测不同的收件结构。当前保留一项明确兼容行为，见 §5.2。 [F_109 的取舍](../../../features/agent_teams/F_109_send-message-recipient-parameter-split.md#决策)
- **全员多播按集合精确匹配。** 对整个名册逐人写入会增加记录和通知数量。精确匹配可引导调用方使用一条广播记录，同时保留包含未知名字的普通多播的错误反馈。 [F_12 的取舍](../../../features/agent_teams/F_12_multicast-full-roster-rejection.md#决策)
- **正文限制放在共有入口。** 以字符数约束消息体量，所有收件路径统一处理超限。产物落共享文件后可用一条短消息交接。 [F_64 的取舍](../../../features/agent_teams/F_64_message-channel-policy-and-content-size-guard.md#决策)

## 5. 详细设计

### 5.1 正文校验与产物交接

`_SendMessageBase.invoke()` 对字符串 `content` 和可选 `summary` 去首尾空白。正文为空或超过 `MAX_CONTENT_CHARS` 时，在收件分派和写库前失败。长度按 `len(content.strip())` 的字符数计。恰好 2000 字符时继续收件分派，超过 2000 时在启动收件人或写消息之前拒绝。该限制适用于完整投递、调度汇报和调度同伴通信形态，所有收件人共用。 [正文入口](../../../../../openjiuwen/agent_teams/tools/tool_message.py)

超限错误给出实际长度和上限，提示先将正文写入团队信息块所示的共享产物目录，再发送路径和一两句摘要。消息拆片不属于该交接方式。工具入参 `summary` 是结果中的摘要字段，交给消息持久层的正文来自 `content`。需随消息传递的路径和摘要写在 `content`。 [超限提示](../../../../../openjiuwen/agent_teams/tools/locales/cn.py) · [写入入口](../../../../../openjiuwen/agent_teams/tools/message_manager.py)

### 5.2 收件参数与调度变体

| 形态 | 参数和分派 |
| --- | --- |
| 完整投递 | `to` 为字符串，单个成员走单播，`*` 走广播。使用 `targets` 数组走多播。 |
| 调度成员默认汇报 | 只接受 `to="leader"` 或 `to="user"`，运行时也拒绝 `targets`。角色词 `leader` 解析为实际 Leader 名称。 |
| 调度成员启用互发 | 复用完整投递，在 `to` 或 `targets` 中先解析 `leader`，再进入对应的共享投递路径。 |

完整投递通常只接受一个收件字段。两者同时提供时，`to` 必须是字符串，`targets` 必须是单元素字符串数组，两个字符串分别去首尾空白后精确相等，才复用 `to` 的分派规则。成功时附通用兼容提示。当前 `to="*"` 与 `targets=["*"]` 同时传入也符合重复条件，实际走广播，结果以 `data.type` 为准。单独传 `targets=["*"]` 时由多播校验拒绝。普通多播入口只填单元素 `targets` 时仍按多播处理。旧式 `to` 数组和能解析为数组的 JSON 字符串会提示改用 `targets`。多播数组的元素类型由 schema 表达，直接调用时实际实现会丢弃非字符串项和空项。 [完整分派](../../../../../openjiuwen/agent_teams/tools/tool_message.py)

普通单播校验名册中存在对应成员。伪成员 `user` 不走名册检查，Leader 直接用普通回复面对用户，群聊也有自己的公开回复入口。两种情况下，消息工具会拒绝向 `user` 发送。调度互发开关及其角色解析沿用[任务图调度 D](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md#443-teammate-执行与通信边界)。 [工具形态选择](../../../../../openjiuwen/agent_teams/tools/tool_factory.py)

### 5.3 多播、广播与结果语义

多播先去空白、滤掉空项并按输入顺序去重，拒绝空结果和 `*`、`user`。有团队后端时，用清洗后的目标集合比较当前非空名册。名册查询排除调用成员，保留其他成员各自的状态，不按在线或可唤醒状态再筛选。精确相等时拒绝，并提示用 `to="*"`。若集合额外含有未知名字，仍逐项校验并反馈失败；已知成员可以继续投递。 [多播入口](../../../../../openjiuwen/agent_teams/tools/tool_message.py) · [名册投影](../../../../../openjiuwen/agent_teams/tools/team.py)

多播为有效目标一次批量写入定向消息，事务完成后逐目标通知。有效目标的批量写入失败时，整批有效目标报告失败。广播只写一条广播记录，再发布广播通知。单播及有效多播目标可在写入前尝试启动或恢复具名收件人，广播走批量启动未启动成员的路径。调度任务交接和成员退场条件仍由任务图调度 D 维护。 [写入与通知](../../../../../openjiuwen/agent_teams/tools/message_manager.py) · [成员唤醒入口](../../../../../openjiuwen/agent_teams/tools/tool_message.py)

批量事务覆盖数据库消息记录。若启用会话文件存储并具备会话 ID，持久层先尝试将正文写入会话文件，成功后消息记录保存 `#file#` 占位；文件写入遇到 `OSError` 或 `ValueError` 时回退为内联正文。 [消息持久层](../../../../../openjiuwen/agent_teams/tools/database/message_dao.py)

### 5.4 写入、通知与已读

多播结果的 `delivered` 表示对应目标的消息记录已写入，`failed` 列出未知目标或写入失败原因。只有无失败目标才返回 `success=true`。通知在写入完成后尝试发布，发布异常会记录日志，已写入的消息保留，工具仍按写入结果返回。 [消息管理器](../../../../../openjiuwen/agent_teams/tools/message_manager.py)

普通成员的邮箱处理器在 `deliver_input()` 返回后将消息计入交付批次，并在 `finally` 批量标记该批消息。单播和多播的定向消息各自更新行上的 `is_read`。广播按团队和成员维护 `read_at` 水位，同一批的广播用其中时间最新的一条推进水位。待中断处理时，普通消息延后消费，获准的审批消息在恢复中断前单独标记。`user` 伪成员以及符合条件的被动人类成员可由 Leader 代为确认。这里的已读记录邮箱消费进度，模型回合完成或真人阅读属于后续行为。 [邮箱处理](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/message.py) · [批量已读](../../../../../openjiuwen/agent_teams/tools/message_manager.py) · [广播水位](../../../../../openjiuwen/agent_teams/tools/database/message_dao.py)

### 5.5 宿主输入的收件人解析

普通交互绑定 Team backend 时，字符串先解析为 payload。由解析产生或直接传入的 `OperatorMessage` 和 `HumanAgentMessage` 共用收件人解析。实际成员名按当前名册精确匹配，`None`、`all` 和 `*` 沿各消息类型及输入形式的规则分派。已知目标按原顺序保留，未知目标合并成一条默认输入，保留未知提及文本并附在已匹配项之后。`#` 通道折回 Leader，`$sender` 通道折回 sender 的 avatar 驱动路径，仍受该路径的成员能力与可用性校验。分段输入折回时取首条未知目标的正文。运行时按解析后的顺序逐项交付，首个失败会结束本批投递并返回其失败结果，前面已成功的投递保留。

绕过运行时分派直接调用 `HumanAgentInbox` 定向发送时，由该入口校验名册，未知目标返回 `unknown_member:<target>`。`UserInbox.direct` 的名册校验由调用方负责，未取得消息 ID 时返回 `send_failed:<target>`。内部 `send_message` 的收件参数和群聊显式 `mentions` 沿各自规则。本节对应 [F_23「决策」](../../../features/agent_teams/F_23_strict-recipient-match-fold-unknown-mentions.md#决策)。 [Interaction Views S](../../../specs/agent_teams/S_07_interaction-views-and-hitt.md) · [字符串路由](../../../../../openjiuwen/agent_teams/interaction/router.py) · [运行时分派](../../../../../openjiuwen/agent_teams/runtime/manager.py)

## 6. 影响面与实施设计

| 实施单元 | 责任与依赖 | 验证入口 |
| --- | --- | --- |
| 正文与产物边界 | 公共入口在分派之前校验正文，错误说明给出文件交接方式。 | V-01 |
| 收件字段与变体 | 工具工厂选择可达范围，运行时按字段分派并执行兼容检查。 | V-02、V-03 |
| 多播与广播 | 名册和持久化层提供批量写入、广播记录、失败反馈与通知。 | V-04、V-05 |

现有工具 S 维护当前接口和消息契约。本文关联三份历史 F，并以当前代码区分历史写法与有效分派行为。

## 8. 验证设计与通过条件

| 编号 | 操作与通过条件 | 验证入口 |
| --- | --- | --- |
| V-01 | 对各工具形态和收件路径提交去空白后为空、2000 和 2001 字符的正文。空和超限正文在分派前拒绝，2000 字符可继续。超限提示包含实际长度、上限和文件交接方式。 | [正文与投递用例](../../../../../tests/unit_tests/agent_teams/tools/test_tool_message.py) |
| V-02 | 验证单独 `to`、单独 `targets`、旧数组形态、两个字段冲突和单项重复的兼容例外。区分纯单元素多播与按 `to` 投递，分别核对 `targets=["*"]` 单独传入和与 `to="*"` 一起传入的结果。 | [收件与多播用例](../../../../../tests/unit_tests/agent_teams/test_team_tools.py) |
| V-03 | 分别装配默认调度成员与启用互发的调度成员。默认形态拒绝 `targets`，开放形态可投递并正确解析 `leader`。 | [调度通信变体用例](../../../../../tests/unit_tests/agent_teams/tools/test_scheduled_member_messaging.py) |
| V-04 | 用精确匹配名册的集合发起多播，观察广播提示且无消息写入。再加入未知目标，检查已知目标可投递并分别报告结果。 | [收件与多播用例](../../../../../tests/unit_tests/agent_teams/test_team_tools.py) |
| V-05 | 注入批量写入失败与写入成功后的通知失败。核对批量写入失败的返回结果、通知失败时仍可读取已持久化消息，以及后续邮箱消费分别更新定向消息 `is_read` 和广播 `read_at`。 | [消息管理器用例](../../../../../tests/unit_tests/agent_teams/test_message_manager.py) |

## 9. 设计风险与已知限制

全员多播约束依赖当前名册快照，按精确集合匹配。多播结果描述写入事实，通知投递和消费另有状态。产物交接规则通过错误提示和工具说明引导，正文长度检查不会替调用方创建文件或改写正文。

## 10. 按日期记录的评审与设计修订

草案按已确认的合建范围整理。

- 2026-11-09，本会话用户确认设计正文，按当前代码已实现的范围归档。实施与历史验证依据见第 11 节。

## 11. 参考与交接

直接实施记录与历史验证证据

- [F_109 收件参数分离](../../../features/agent_teams/F_109_send-message-recipient-parameter-split.md)
- [F_12 全员多播限制](../../../features/agent_teams/F_12_multicast-full-roster-rejection.md)
- [F_64 正文上限与产物交接](../../../features/agent_teams/F_64_message-channel-policy-and-content-size-guard.md)

章节背景仅引用 [F_126「决策」第 3、4 项](../../../features/agent_teams/F_126_scheduled-member-peer-messaging.md#决策)，用于解释工具形态装配和 `leader` 角色词解析。

后续若调整收件结构、分派或消息写入，按第 6 节的责任和第 8 节的通过条件核对，实际实施与验证记录归关联 F。


### 可读的旧格式关联原稿

这些原稿保持原文件形态，以直接链接定位。

- [swarmchat_design](../SSD-0012-swarmchat-design/swarmchat_design.md)
