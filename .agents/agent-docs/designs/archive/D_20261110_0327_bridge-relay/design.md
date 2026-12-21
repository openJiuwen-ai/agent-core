---
id: D-20261110-0327-bridge-relay
type: D
title: Team Bridge 成员与远端文本中继
slug: bridge-relay
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-10'
updated: '2026-11-10'
archived-date: '2026-11-10'
domain: messaging
modules:
- agent-teams
tags:
- bridge
- text-relay
scope: Local Team Bridge member, remote text relay and host lifecycle
related:
- D-20261110-0327-external-direct-access
- D-20261109-1431-external-harness-members
- D-20261110-0034-inbound-rendering
- D-20261109-1458-hitt-human-members
files: []
path_topic: bridge-relay
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team Bridge 成员与远端文本中继

## 1. 设计定位与阅读说明

本文按 F_07 与当前代码整理 Bridge 的本地代理成员、消息中继和宿主责任。Bridge 由本地队员代理远端 Agent，团队的消息写入、调度和工具调用仍经本地成员完成。

## 2. 背景、目标与范围

远端 Agent 可能有自己的宿主和协议，只能收发文本。Bridge 让 Team 通过有独立成员身份的本地代理向远端获取文本，并在正常成员轮次中决定如何继续协作。

范围包含 Bridge 成员声明及动态登记、适配器注入、消息包装、远端回复回注和降级。远端进程管理、具体协议实现与鉴权由宿主承担。共享 Team 数据及工具的接入见[外部直连](../D_20261110_0327_external-direct-access/design.md)，Team 托管的外部运行时见[外部 Harness 成员接入](../D_20261109_1431_external-harness-members/design.md)，HITT 人类成员另有[专门设计](../D_20261109_1458_hitt-human-members/design.md)。

## 3. 设计约束、假设与待决问题

- 远端通过 `relay(member_name, text)` 取得文本并返回文本。它在这条链路中无 Team 数据库、任务板或原生 TeamTools 入口。
- 远端连接、超时、重试和资源关闭由宿主或其适配器负责。宿主必须在新 Backend 实例需要远端能力时注入可用适配器。
- Bridge 会按配置把展开后的消息和发件方信息送往远端。宿主负责传输边界和数据授权。

## 4. 总体方案与设计取舍

### 4.1 方案概览

Team 先将 Bridge 登记为本地成员。处理发给该成员的普通入站消息时，框架展开模板、按 Bridge 配置包装纯文本，经注入的适配器转交远端，然后把原消息和远端回复一起送入本地代理下一轮。代理使用队内工具继续协作。

### 4.2 关键决策

- 让代理成员负责任务认领和对团队发言。远端回复进入代理上下文，由代理按角色约定决定是否原样转述、调用工具或保持沉默。
- 适配器由宿主按成员名注入，不根据 `protocol` 字符串自动发现或创建适配器。

### 4.3 替代方案与排除理由

需要以自身 Team 身份直接读写任务与消息的进程适合使用直连。只提供文本交互的远端适合使用 Bridge，借助本地成员保留任务和消息的 Team 侧语义。

## 5. 详细设计

### 5.1 声明、能力上限与登记

- `TeamAgentSpec.enable_bridge` 默认关闭，关闭时声明预置 Bridge 会在配置校验失败。程序化建队可在声明的能力上限内关闭本次运行的 Bridge，此时跳过预置成员登记并移出 Bridge 索引。
- 动态登记使用独立的 Leader 工具 `spawn_bridge_agent`，工具可见性受团队模式与有效 Bridge 开关约束，调用时还会复查开关。公开描述可省略，私有 `prompt` 不能为空。登记创建角色为 `BRIDGE_AGENT` 的常规成员行，初始为 `UNSTARTED` / `IDLE`。私有角色输入和公开成员描述分开维护。
- Backend 为预置或动态成员维护 Bridge spec，记录 `mailbox_inject_mode`、`protocol` 和 `adapter_config`。这些配置用于描述成员与宿主适配需求。普通成员记录与本进程的 spec、适配器对象有不同的生命周期。

### 5.2 适配器注册与宿主生命周期

`BridgeProtocolAdapter` 定义 `connect`、`relay` 和 `close`。宿主调用 `connect` 时提供成员名、适配器配置、私有提示和简短团队概况，再用 `TeamBackend.set_bridge_adapter(member_name, adapter)` 为已登记的 Bridge 成员绑定适配器。传 `None` 解除绑定，未知成员名抛出 `KeyError`。框架只在消息中继时调用 `relay`。成员关闭、适配器替换和团队收尾时，由宿主调用适配器的幂等 `close`。

适配器注册表属于当前 `TeamBackend` 实例。实例重建时宿主需要重新绑定适配器，普通成员行也无法还原动态 Bridge 的 `mailbox_inject_mode`、`protocol` 和 `adapter_config`。

### 5.3 文本包装、回注和已读

1. 邮箱处理器为 `BRIDGE_AGENT` 角色处理普通入站消息时，先解析框架模板，取展开后的正文。待审批中断会暂缓普通消息，运行时失败信号经专门渲染路径投递。`PASSTHROUGH` 给正文加简短发件方标题，含广播提示。`REPHRASE` 补上角色、公开描述和消息类型，仍保留原正文。当前中继路径没有传入 `task_hint`。
2. 处理器逐条等待 `adapter.relay` 返回。已有 Bridge spec 但未绑定适配器，或 `relay` 抛出普通异常时，回注相同的 `REMOTE_UNAVAILABLE_SENTINEL`，异常另记日志。空字符串是有效回复，按空文本回注。若缺少 Bridge spec，则直接按普通成员入站格式投递。
3. 本地输入包含原发件人、展开正文、原消息的绝对发送时间和远端回复或降级提示，经常规 `deliver_input` 送入代理。只有本地投递返回后才将该消息纳入批量已读写入。远端已返回而本地投递失败时，后续邮箱处理仍可能再次中继该消息。
4. 本地代理按实际调度模式使用队内工具，没有独立的远端咨询工具。其角色提示要求在决定发回结果时原样转述，在收到不可用提示时尝试作为普通队员处理或告知发件人。转述由本地代理主动发消息。远端说明生成辅助函数由宿主按需调用。

### 5.4 异常与恢复

核心中继不设置统一超时，也不自动重试适配器调用。普通异常进入降级，任务取消沿调用链传播。超时、取消远端请求、重连和重复请求处理由宿主协议与适配器负责。

## 6. 影响面与实施设计

- Bridge 的成员登记和工具位置见 [Agent Teams 架构](../../../architecture/agent-teams/architecture.md)。声明校验、工具和运行绑定分别由 [TeamAgentSpec](../../../../../openjiuwen/agent_teams/schema/blueprint.py)、[成员工具](../../../../../openjiuwen/agent_teams/tools/tool_member.py)与 [TeamBackend](../../../../../openjiuwen/agent_teams/tools/team.py)维护。
- 文本中继与回注由[消息处理器](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/message.py)、[远端包装](../../../../../openjiuwen/agent_teams/agent/bridge_outbound_wrap.py)和[本地回注](../../../../../openjiuwen/agent_teams/agent/bridge_inbound_compose.py)维护。宿主适配器接口见 [BridgeProtocolAdapter](../../../../../openjiuwen/agent_teams/interaction/bridge_protocol.py)，远端提示辅助函数见 [bridge_remote_brief](../../../../../openjiuwen/agent_teams/prompts/bridge_remote_brief.py)。

## 7. 兼容与迁移

F_07 记录了早期通用 spawn 入口、描述字段约束和超时设想。当前使用独立的 `spawn_bridge_agent`、可选公开描述和宿主自管的协议生命周期，见 §5。

## 8. 验证设计与通过条件

- 关闭能力时拒绝预置成员声明，启用后可用独立工具登记 Bridge，适配器可按成员注入与解除。覆盖依据见[配置校验](../../../../../tests/unit_tests/agent_teams/test_bridge_schema.py)、[登记工具](../../../../../tests/unit_tests/agent_teams/tools/test_bridge_spawn_tool.py)及 [Backend 测试](../../../../../tests/unit_tests/agent_teams/tools/test_bridge_backend.py)。
- 验证两种包装、模板展开后再中继、无适配器及异常降级、远端回复与原消息回注。覆盖依据见[入站处理](../../../../../tests/unit_tests/agent_teams/agent/test_bridge_inbound_deliver.py)和[包装及回注](../../../../../tests/unit_tests/agent_teams/agent/test_bridge_wrap_compose.py)测试。

## 9. 设计风险与已知限制

远端等待时间会影响本地代理接收该消息的速度。宿主需要根据远端协议选择超时、重试和取消策略。Bridge 保留本地代理的工具与调度职责，远端仅能通过文本影响其下一轮输入。

## 10. 按日期记录的评审与设计修订

2026-11-10 用户在本次会话确认设计正文，按当前代码已实现的范围归档。历史实施和验证记录见§11所引 F。

## 11. 参考与交接

- [F_07 Bridge Agent](../../../features/agent_teams/F_07_bridge-agent.md)直接记录 Bridge 成员、适配器协议和远端文本往返的历史实现。当前入口、宿主责任和异常语义以 §5 为准。
- 普通入站消息及时间字段见[入站消息渲染与时间语义](../D_20261110_0034_inbound-rendering/design.md)。本地 Bridge 角色提示与其他 Rails 的边界见 [Prompts 与 Team Rails](../../../specs/agent_teams/S_09_prompts-and-rails.md)。
