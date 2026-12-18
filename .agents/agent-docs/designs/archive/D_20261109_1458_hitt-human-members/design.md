---
id: D-20261109-1458-hitt-human-members
type: D
title: HITT 人类成员与交互
slug: hitt-human-members
status: shipped
stage: archive
author: henry hu
reviewers: ["用户（本会话）"]
created: '2026-11-09'
updated: '2026-11-09'
approved-date: '2026-11-09'
archived-date: '2026-11-09'
domain: messaging
modules:
- agent-teams
tags:
- hitt
- human-agent
- passive-human
- messaging
scope: HITT 人类成员登记、Avatar 控制者通道、团队通知和被动成员工具透传
related:
- SDD-0015
- SDD-0002
files: []
path_topic: hitt-human-members
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。实施范围与验证结果按正文原版本解释。
related_sources:
- id: swarmchat_design
  path: ../SSD-0012-swarmchat-design/swarmchat_design.md
---

# HITT 人类成员与交互

## 1. 设计定位与阅读说明

本文根据现行代码和历史 F 补记 Human-in-the-Team（HITT）能力。重点是让真人以正式成员身份参与协作，同时区分成员身份、输入来源和权限。现行契约见 [HITT 交互规约](../../../specs/agent_teams/S_07_interaction-views-and-hitt.md) 和 [Agent Teams 架构](../../../architecture/agent-teams/architecture.md)。

## 2. 背景、目标与范围

真人需要收到分配给自己的任务和消息，能够以团队成员身份回复、完成工作或参与验证。有的宿主需要 Avatar 代执行，有的宿主已经能直接处理通知和调用工具。两种用法共用团队名册、任务看板和消息通道，但有不同的执行、通知和已读边界。

本设计覆盖人类成员的能力开关、身份登记与恢复、Avatar 控制者通道、消息和任务通知、被动成员工具透传。团队的通用任务编排见 [任务图调度设计](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md)。[团队群聊](../SSD-0012-swarmchat-design/swarmchat_design.md) 和 [SwarmFlow 人工输入](../D_20260608_swarmflow-stateful-sessions-and-human/design.md) 分别维护群聊路由和工作流输入。Bridge 的远端代理协作及业务宿主 UI 各自维护。

## 3. 设计约束、假设与待决问题

- 团队成员表维护成员身份与角色。宿主负责将外部操作者映射到相应的 sender，Core 校验该名字在团队名册中的角色。
- 团队能力开关与成员名册分开。开启 HITT 允许登记人类成员，团队也可以暂时没有人类成员。
- Avatar 转发授权由控制者输入与角色提示词表达，工具层仍按角色和工具现有规则约束调用。提示词行为约束与被动工具执行器的硬许可分别验证。
- 本补记按代码所体现的接口和行为编写。宿主负责绑定和呈现通知，Core 不以回调送出作为真人已阅读的凭据。

## 4. 总体方案与设计取舍

```mermaid
flowchart LR
    A[宿主交互入口] --> B[TeamRuntimeManager]
    B --> C[HumanAgentInbox]
    C -->|无目标的控制者输入| D[Avatar 协调队列]
    C -->|定向或广播| E[团队消息总线]
    B -->|被动成员结构化调用| F[PassiveToolExecutor]
    F --> G[成员消息或任务工具]
    E --> H[Leader 通知链路]
    H -->|按成员绑定回调| I[外部控制者]
    E --> J[Avatar 邮箱]
```

- **成员身份与运行形态分离。** 两类人类成员都能持有任务并有团队消息地址。Avatar 走受控的本地执行，被动成员只登记身份，避免为直接操作团队工具的人类启动额外运行时。
- **按通道区分意图。** Avatar 区分控制者指令、给控制者看的团队通知和团队委托人 `user`。被动工具调用使用专门的结构化载体，以便在执行前校验 sender、角色和工具权限。
- **发送与消费分离。** 写入消息时保留未读状态。Avatar 实际消费后再标记，Leader 负责把被动成员的消息直接送往宿主回调并推进其已读状态。回调与 Avatar 内部邮箱分别消费，允许真人收到通知而无需等 Avatar 处理。

## 5. 详细设计

### 5.1 登记、角色与恢复

[TeamAgentSpec](../../../../../openjiuwen/agent_teams/schema/blueprint.py) 的 `enable_hitt` 是能力上限。`build_team(enable_hitt=...)` 可继承或关闭已允许的能力，不能打开 Spec 禁止的能力。团队构建时登记预定义的两类人类成员。Leader 可通过 `spawn_human_agent` 新建 Avatar；面向 Leader 的动态 `spawn_passive_human` 工具仅在群聊模式且 HITT 开启时暴露。仅开启 HITT 不会隐式注入默认 Avatar。

| 角色 | 启动和执行 | 成员状态来源 |
| --- | --- | --- |
| `HUMAN_AGENT` | 受控制者驱动的本地 Avatar，走成员 spawn 路径，由原生 Harness 执行。 | 持久化成员行记录角色，恢复时按角色重建运行上下文。 |
| `PASSIVE_HUMAN` | 有团队身份和消息地址，注册即为 READY，没有 Avatar、LLM 或协调循环。 | 持久化成员行记录角色，恢复名册时保留身份，运行时启动器跳过该角色。 |

成员数据库是角色事实来源，旧表缺少 role 字段时迁移并采用既有 `teammate` 默认值。队友默认使用匿名协作规则，`expose_human_agents_to_teammates` 控制是否显示人类角色标记。HITT 契约按有效能力和角色装配，动态成员名单由统一名册表达。

### 5.2 Avatar 控制者、团队消息与 `user`

[HumanAgentInbox](../../../../../openjiuwen/agent_teams/interaction/human_agent_inbox.py) 校验 sender 并按目标分派。没有目标的 Avatar 输入经过其协调队列并标为 `from="controller"`，避免在 Harness 未启动时绕过协调层。显式目标或广播按登记的人类成员身份发到团队消息总线，两类角色都可使用。被动成员的无目标输入返回 `passive_member_no_avatar`。Avatar 尚不可用、sender 未登记或目标不存在时，也返回可区分的失败。

Avatar 通过纯文本回复控制者。团队 `user` 是 Leader 侧委托人的独立地址，团队内的代发仅在控制者明确指示且当前消息工具允许目标时使用。团队消息和任务指派以 `for="controller"` 标记给控制者看的通知。角色提示词要求 Avatar 对这类通知保持静默，等待后续控制者指令。角色策略见 [HumanAgent 策略](../../../../../openjiuwen/agent_teams/prompts/cn/human_agent_policy.md)。

### 5.3 通知、邮箱与任务归属

[消息处理器](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/message.py) 从持久化消息行读取内容，交付时展开框架模板，按可达的人类成员绑定回调。完全关闭的成员不再收团队广播，退出请求中的成员仍可收到移除通知。消息回调的交付与 Avatar Harness 解耦。

- 点对点消息写入 `is_read=False`，广播的已读由每个成员的广播水位表达。Avatar 的普通邮件成功交给自身输入通道后由邮箱处理器批量确认，未交付的邮件保留待消费。Leader 的控制者回调不替 Avatar 推进读状态。
- Leader 处理被动成员的消息时，在检查是否绑定回调前尝试确认已读。缺少回调也会尝试确认，回调失败不会撤销已读；已读写入失败记录日志并继续尝试回调。读状态是团队消息消费记录，无法证明真人已经阅读。
- 团队任务保护使用仍在团队中的人类 assignee 与活跃任务状态。任务编辑、取消或改派走既有校验，已离队的成员解除任务保护。该判定与通知可达范围分别维护。

### 5.4 被动成员工具透传

[运行时派发](../../../../../openjiuwen/agent_teams/runtime/manager.py) 接收 `HumanAgentToolCall`，验证 HITT 已启用、sender 是已登记的被动成员、团队运行时可用。Avatar 继续通过其工具循环执行，运行时拒绝为 Avatar 走透传通道。被动成员无目标的自然语言输入返回 `passive_member_no_avatar`，定向消息和广播仍通过 Inbox。

[角色工具集](../../../../../openjiuwen/agent_teams/tools/tool_permissions.py) 为 Avatar 提供 `view_task`、`member_complete_task`、`verify_task` 和 `send_message`。`verify_task` 仍校验审核人身份。Avatar 没有 `claim_task`，调度模式下的消息目标由团队对等消息配置和角色工具工厂决定。

[被动工具执行器](../../../../../openjiuwen/agent_teams/interaction/passive_tool_executor.py) 以成员身份复用同四个工具，自主模式还允许显式 `claim_task`。调度模式移除 `claim_task`，其 `send_message` 固定采用向 Leader 汇报的形态。工具内的角色、任务归属等校验继续生效。结果经 `DeliverResult` 同步返回文本和结构化数据。

## 6. 影响面与实施设计

| 实施单元 | 责任与验证边界 |
| --- | --- |
| 能力、名册与角色恢复 | Spec 与团队实例开关、持久化成员角色及两类成员的启动差异。 |
| Avatar 输入、输出与身份可见性 | 控制者标记、纯文本回复、显式代发规则、匿名协作与名册角色标记。 |
| 团队通知与邮箱 | 模板交付渲染、成员回调、Avatar 与被动成员的已读时机。 |
| 被动成员工具调用 | 结构化入口、身份校验、调度模式许可和同步返回。 |

已有 S 继续维护交互契约。模块概述与架构同步角色说明，历史实际验证保存在直接关联的 F。

## 7. 兼容与迁移

保留既有 Avatar 的受控交互和已有成员表角色。早期 F 记录的默认 Avatar 注入与独立 HITT 名册属于历史演进，现行团队采用显式登记和统一名册。被动成员使用独立角色值，旧 Avatar 记录不因新增角色而改变运行形态。

## 8. 验证设计与通过条件

| 验证 ID | 场景和操作 | 通过条件 |
| --- | --- | --- |
| D-20261109-1458-hitt-human-members-V-01 | 检查预定义成员、空名册、关闭能力及普通团队与群聊的动态工具，重开已有及旧格式成员库 | 角色可恢复，空名册无隐式 Avatar。被动成员无执行运行时，其动态创建工具仅在启用 HITT 的群聊可用。 |
| D-20261109-1458-hitt-human-members-V-02 | 分别送入控制者输入、团队委托人消息及任务通知，并切换队友可见性 | Avatar 的控制者指令、纯文本回复和代发通道可区分；通知保持静默语义；名册角色标记服从可见性开关。 |
| D-20261109-1458-hitt-human-members-V-03 | 向两类成员发送点对点和广播，比较直发已读位和广播水位，测试有回调、无回调及回调失败 | Avatar 只对交付的普通邮件确认已读。被动成员在 Leader 通知路径确认，回调存在与否不改变该时机。 |
| D-20261109-1458-hitt-human-members-V-04 | 以 Avatar、未登记 sender 和被动成员分别提交工具调用，切换自主与调度模式 | 身份不匹配被拒绝；被动成员按模式取得有限工具集，调用返回正确文本与数据，权限外操作不执行。 |

现有验证入口包括 [HITT 用例](../../../../../tests/unit_tests/agent_teams/test_hitt.py)、[角色恢复用例](../../../../../tests/unit_tests/agent_teams/test_human_agent_role_restore.py)、[派发用例](../../../../../tests/unit_tests/agent_teams/runtime/test_dispatch_payload.py) 和 [被动工具用例](../../../../../tests/unit_tests/agent_teams/interaction/test_passive_tool_executor.py)。

## 9. 设计风险与已知限制

宿主需绑定成员回调以展示团队通知。Avatar 的显式代发语义由提示词引导，和被动成员的工具许可校验是两层独立约束。被动成员的裸输入没有可驱动的执行对象。

## 10. 按日期记录的评审与设计修订

| 日期 | 确认方 | 主题 | 结论 | 依据 |
| --- | --- | --- | --- | --- |
| 2026-11-09 | 用户（本会话） | HITT 设计补记正文与已实现范围 | 确认正文并同意归档 | 按当前代码确认覆盖范围，历史验证证据见关联 F。 |

## 11. 参考与交接

### 直接实施记录

- [F_04 HITT 基础能力（F_20261107_1732_agent-teams-hitt-human-in-the-team）](../../../features/agent_teams/F_04_hitt-human-in-the-team.md)。覆盖分层能力开关、成员登记与结构化入站通道。默认 Avatar 注入属于历史行为。
- [F_13 Avatar 代发消息（F_20261107_1732_agent-teams-human-agent-send-message）](../../../features/agent_teams/F_13_human-agent-send-message.md)。覆盖 Avatar 在控制者指令下使用 send_message 代发。
- [F_14 团队事件渲染（F_20261107_1732_agent-teams-human-agent-team-event-rendering）](../../../features/agent_teams/F_14_human-agent-team-event-rendering.md)。覆盖团队消息与任务指派对人类成员的通知语义。
- [F_15 角色持久化（F_20261107_1732_agent-teams-human-agent-role-persistence）](../../../features/agent_teams/F_15_human-agent-role-persistence.md)。覆盖成员角色写入、旧表迁移及恢复时的角色识别。
- [F_18 队友视角的身份可见性（F_20261107_1732_agent-teams-hide-human-agent-role-from-teammate）](../../../features/agent_teams/F_18_hide-human-agent-role-from-teammate.md)。覆盖匿名协作默认行为和人类身份可见性开关。
- [F_20 Avatar 邮箱未读（F_20261107_1732_agent-teams-human-agent-mailbox-unread-flip）](../../../features/agent_teams/F_20_human-agent-mailbox-unread-flip.md)。覆盖 Avatar 邮箱入站后保持未读，直到实际消费。
- [F_73 控制者通道与团队 user 分离（F_20261107_1732_agent-teams-avatar-controller-channel-separation）](../../../features/agent_teams/F_73_avatar-controller-channel-separation.md)。覆盖 Avatar 控制者的输入标记、回复通道和团队代发边界。
- [F_111 被动人类成员（F_20261107_1732_agent-teams-passive-human-member）](../../../features/agent_teams/F_111_passive-human-member.md)。覆盖无 Avatar 的成员登记、通知与受限工具透传。

- [HITT 契约/名册按生命周期拆分 + 补完 HITT/Bridge 外置化](../../../features/agent_teams/F_50_hitt-contract-roster-split-and-finish-md-externalization.md)。静态契约和动态名册首次拆分的历史实施，包含 HITT/Bridge 模板外置。独立名册是过渡形态。
- [统一成员名册 + 团队 section 全静态化](../../../features/agent_teams/F_52_unify-member-roster-and-static-sections.md)。统一名册、HITT 契约静态化和 Bridge 自契约分离的实施。现行动态名册投递另见成员上下文 D。

### 按章节引用

以下是上述 F_50、F_52 直接历史实施的章节定位，不是仅作背景的外部记录。F_50 的 HITT 契约/名册首次拆分、F_52 的统一名册及静态契约均归本 D；独立名册只代表历史过渡形态。

- [F_50 HITT 契约与名册的首次拆分](../../../features/agent_teams/F_50_hitt-contract-roster-split-and-finish-md-externalization.md#d1team_hitt-按信息生命周期拆成契约--名册) 说明静态规则与动态成员状态分离的历史依据。
- [F_52 统一名册及人类角色标记](../../../features/agent_teams/F_52_unify-member-roster-and-static-sections.md#d1统一名册--human-标记删-team_hitt_roster) 与 [HITT 契约静态化](../../../features/agent_teams/F_52_unify-member-roster-and-static-sections.md#d3hitt-契约静态化_sync_dynamic_sections-不碰-builder) 说明现行统一名册和按能力装配的来源。

### 实施归属补充

F_50、F_52 的唯一归属保持本 D。直接范围是 HITT 静态契约、人类角色标记与统一名册；其中 Bridge 模板及自契约分项在相关设计中作为协作背景，不增加第二个所属 D。现行动态名册投递由[成员身份与上下文 D](../D_20261110_0005_member-context/design.md)维护，本 D 不重复维护该投递协议。

当前实现入口 [sections.py](../../../../../openjiuwen/agent_teams/prompts/sections.py) · [team_context.py](../../../../../openjiuwen/agent_teams/team_context.py)。


## 关联口径收敛前原文（2026-11-19）

以下保留调整前的引用分类与原句；仅收敛阅读口径，未改变 F 的唯一所属 D、历史实施事实或原验证记录。

<details>
<summary>查看调整前原文</summary>

`````markdown
### 按章节引用

- [F_50 HITT 契约与名册的首次拆分](../../../implementation-records/F_agent-teams_hitt-human-members_hitt-contract-roster-split-and-finish-md-externalization_20260703.md#d1team_hitt-按信息生命周期拆成契约--名册) 说明静态规则与动态成员状态分离的历史依据。
- [F_52 统一名册及人类角色标记](../../../implementation-records/F_agent-teams_hitt-human-members_unify-member-roster-and-static-sections_20260706.md#d1统一名册--human-标记删-team_hitt_roster) 与 [HITT 契约静态化](../../../implementation-records/F_agent-teams_hitt-human-members_unify-member-roster-and-static-sections_20260706.md#d3hitt-契约静态化_sync_dynamic_sections-不碰-builder) 说明现行统一名册和按能力装配的来源。

### 实施归属补充

- [HITT 契约/名册按生命周期拆分 + 补完 HITT/Bridge 外置化](../../../implementation-records/F_agent-teams_hitt-human-members_hitt-contract-roster-split-and-finish-md-externalization_20260703.md)。静态契约和动态名册首次拆分的历史实施，包含 HITT/Bridge 模板外置。独立名册是过渡形态。
- [统一成员名册 + 团队 section 全静态化](../../../implementation-records/F_agent-teams_hitt-human-members_unify-member-roster-and-static-sections_20260706.md)。统一名册、HITT 契约静态化和 Bridge 自契约分离的实施。现行动态名册投递另见成员上下文 D。


`````

</details>


### 可读的旧格式关联原稿

这些原稿保持原文件形态，以直接链接定位。

- [swarmchat_design](../SSD-0012-swarmchat-design/swarmchat_design.md)
