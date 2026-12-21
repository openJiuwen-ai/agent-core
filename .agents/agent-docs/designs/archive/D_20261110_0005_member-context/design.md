---
id: D-20261110-0005-member-context
type: D
title: Team 成员身份与上下文投递
slug: member-context
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-10'
updated: '2026-11-10'
archived-date: '2026-11-10'
domain: core
modules:
- agent-teams
tags: [team-context, member-identity, prompt-attachment]
scope: Agent Teams 的身份和名册数据、原生运行时上下文附件及外部成员上下文投递
related:
- D-20261109-2345-member-startup
- D-20261109-1431-external-harness-members
- D-20261109-1458-hitt-human-members
files: []
path_topic: member-context
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team 成员身份与上下文投递

## 1. 设计定位与阅读说明

成员需要知道自己的工作约定、所在团队及可协作的成员。这些信息在登记、建队或名册变化时陆续产生。本文按当前代码说明它们如何进入成员会话，以及原生成员和外部 CLI 如何保留各自的投递进度。

## 2. 背景、目标与范围

公开描述给其他成员识别和分工使用，私有提示词归该成员的工作上下文。把这些状态与共享角色准则分开，可以在会话中追加变化，并保持团队静态提示词的稳定性。首次投递需要完整上下文，后续名册变化和私有约定变化可按需更新。

范围涵盖字段归属、静态前缀、`TeamContextTracker` 及原生和外部 CLI 的投递接缝。专家快照与首启输入由[成员登记与启动 D](../D_20261109_2345_member-startup/design.md)维护，外部运行时协议由[外部 Harness 成员 D](../D_20261109_1431_external-harness-members/design.md)维护，真人角色及权限由 [HITT D](../D_20261109_1458_hitt-human-members/design.md)维护。

## 3. 设计约束、假设与待决问题

- 成员与团队记录提供当前数据。成员自己的子 `AgentSession` 保存其投递进度，其他成员分别维护各自的基线。
- 原生路径可用附件管理器时注册 `team.context`，历史消息路径保留为回退。外部 CLI 使用同一 tracker 语义，由其运行时投递。
- 架构和当前契约见 [Agent Teams 概览](../../../architecture/agent-teams/overview.md)、[架构](../../../architecture/agent-teams/architecture.md)、[Prompts 与 Team Rails S](../../../specs/agent_teams/S_09_prompts-and-rails.md)和[外部成员运行时 S](../../../specs/agent_teams/S_27_external-harness-member-runtime.md)。本文沿用现有接口。

## 4. 总体方案与设计取舍

| 层 | 职责 |
| --- | --- |
| 成员 spec 与名册 | 公开 `desc` 供名册使用。私有 `prompt` 与自己的身份信息一起渲染。 |
| 共享静态提示词 | 装配角色准则、协同契约及适用的角色自称。成员身份和可变团队状态由运行时上下文承载。 |
| `TeamContextTracker` | 生成全量上下文或待投递变化，使用成员会话记录各通道的进度。 |
| 原生及外部投递 | 原生优先注册运行时附件，必要时使用历史消息。外部 CLI 将待投递内容拼到普通输入前，或单独公告。 |

- **字段分离与前缀稳定。** F_49 明确了公开描述和私有约定的用途，F_68 将逐成员身份移出共享前缀。F_49 记录的静态私有段、F_68 记录的独立 `team_identity` 附件及外部 CLI 静态系统提示词内嵌身份属于历史形态。当前两类成员均由 tracker 提供身份。
- **由运行时投递器选择载体。** F_70 建立了统一 tracker、成员会话基线及历史追加路径。现行原生路径用单一 `team.context` 附件承载运行时状态，保留 F_70 的历史投递作为回退。历史中已有的对话消息保持其原有内容。

## 5. 详细设计

### 5.1 字段归属与状态渲染

`MemberSpecBase` 提供公开 `desc` 与私有 `prompt`，Leader 与队友沿用这些字段。公开描述参与名册展示，私有提示词进入自身身份中的工作约定。身份优先从自己的成员行取得显示名和非空私有提示词，工作区演进的私有内容也可通过同一通道投递。团队元数据和身份同次出现时合并成 `<team-context>`，名册使用 `roster` 或 `roster-change` 事件，并标明仅作公告。 [成员字段](../../../../../openjiuwen/agent_teams/schema/team.py) · [状态生成](../../../../../openjiuwen/agent_teams/team_context.py)

原生和外部 CLI 的静态构建共享角色契约。普通成员的名称和私有约定由运行时上下文承载。HITT 和 bridge 角色契约中适用的自称仍由相应角色规则渲染。 [静态提示词](../../../../../openjiuwen/agent_teams/prompts/sections.py)

### 5.2 原生附件与历史回退

`TeamPolicyRail` 在 `on_user_message` 和 `before_model_call` 尝试注册优先级为 80 的运行时 `team.context`。后者也能覆盖一轮工具调用中途新出现的团队状态。附件管理器按当前会话查找历史中的全量附件快照，rail 再结合 tracker 的待投递状态选择注册内容。 [原生投递](../../../../../openjiuwen/agent_teams/rails/team_policy_rail.py)

| 场景 | 注册内容 |
| --- | --- |
| 历史没有附件快照，例如首次投递或压缩后快照丢失 | 重新生成当前可用的身份、团队信息和名册，并带上适用的团队准则。 |
| 历史已有快照且 tracker 有变化 | 使用待投递的增量，保留名册加入、离开和变更事件。 |
| 历史已有快照且状态未变 | 重新注册上次已提交的内容，保留附件且避免重复公告。旧会话没有记忆文本时回退到全量快照。 |

有待投递正文或本次注册内容发生变化时，rail 登记提交回调。`ReActAgent` 在 `sync_to_context()` 正常返回后执行回调。管理器按会话在历史尾部追加快照或变化，内容未变时可直接返回。同步抛错时记录日志并跳过当次回调。历史回退由 rail 的注册路径决定。回调仍留在当前回调上下文，后续同一上下文同步成功时才有机会执行。

注册入口缺失、输入钩子没有模型上下文，或注册遇到 `TypeError` / `ValueError` 时可走历史路径。输入钩子把待投递内容放到当前输入批开头便提交基线，此时 ReAct 尚未合并整批输入并写入历史。模型调用前的回退需要模型上下文和成员会话，先在历史尾部追加独立 `UserMessage`，再提交基线。两条路径均保留已经写入的消息。 [同步与回调](../../../../../openjiuwen/core/single_agent/agents/react_agent.py) · [附件管理器](../../../../../openjiuwen/harness/prompts/prompt_attachment_manager.py)

### 5.3 外部 CLI 与会话基线

外部成员的系统提示词承载团队准则。`CliRuntimeBase` 和 `ExternalHarnessMemberRuntime` 都可把 tracker 的待投递文本加在普通输入前，或由 `announce_team_context()` 单独发送。前者等待 `_send_raw()` 返回，后者等待 adapter 的 `send()` 返回，再提交所携带内容的基线。发送抛错时，有正文的待投递变化仍可重新生成。发送返回只表示运行时投递调用完成，模型的消费和已读由各自的路径处理。`ExternalHarnessMemberRuntime` 用同一把锁串行化普通发送和独立公告。`InteractiveInput` 则直接交给 adapter，跳过团队上下文的生成和提交。 [外部 CLI 投递](../../../../../openjiuwen/agent_teams/external/runtime.py) · [外部 Harness 成员投递](../../../../../openjiuwen/agent_teams/external/member_runtime.py)

`team_prompt_context` 保存在成员自己的子会话，记录身份是否已投递、私有提示词和团队信息的更新时间、名册状态，以及适用的准则摘要。附件路径还保存 `last_delivered_text` 供重建后再次注册。`pending_text()` 有正文时保留待提交状态。探针已推进但没有可投递内容时，可直接推进空变更的基线。`commit()` 先更新该成员会话的内存状态，再尝试持久化，保存失败只记日志，内存更新不会回滚。 [基线与持久化](../../../../../openjiuwen/agent_teams/team_context.py)

## 6. 影响面与实施设计

| 实施单元 | 责任 | 验证入口 |
| --- | --- | --- |
| 公开与私有字段 | 保留 spec 字段边界，将逐成员状态交给 tracker。 | V-01 |
| 原生投递 | 根据历史快照与待投递变化注册附件，保留历史追加回退。 | V-02、V-03 |
| 外部投递与基线 | 普通消息或独立公告成功返回后保存进度。 | V-04 |

同步修订 Prompts 与 Team Rails S 中的旧静态身份入口和历史投递说明，现行行为与历史 F 分开维护。

## 8. 验证设计与通过条件

| 编号 | 操作与通过条件 | 验证入口 |
| --- | --- | --- |
| V-01 | 使用不同成员身份和私有约定构造普通成员，检查公开描述和私有约定落入各自通道。改变私有约定后只投递对应更新，团队静态准则保持原有边界。 | [身份与提示词用例](../../../../../tests/unit_tests/agent_teams/test_team_context_inject.py) |
| V-02 | 依次构造首次使用、名册变化、状态未变、Agent 重建和历史快照丢失。检查附件内容为全量、增量或重复注册同一内容，历史快照丢失后恢复全量。 | [Team Policy Rail 用例](../../../../../tests/unit_tests/agent_teams/test_team_policy_rail.py) |
| V-03 | 构造附件入口不可用及附件历史同步异常。分别核对输入头部或历史尾部的回退，以及同步失败时未执行基线提交回调。 | [Team Policy Rail 用例](../../../../../tests/unit_tests/agent_teams/test_team_policy_rail.py) · [附件用例](../../../../../tests/unit_tests/harness/test_prompt_attachment_manager.py) |
| V-04 | 在外部成员路径检查普通输入携带、单独公告、发送抛错、会话重建。成功后保存基线，失败后待投递变化可再次生成。 | [CLI 上下文用例](../../../../../tests/unit_tests/agent_teams/external/test_cli_runtime_team_context.py) · [外部 Harness 成员用例](../../../../../tests/unit_tests/agent_teams/external/test_member_runtime.py) |

## 9. 设计风险与已知限制

原生附件的增量依赖历史里的快照，快照被压缩移除时重新投递全量。输入回退提交基线与整批消息写入历史分属两个步骤，中途失败时可能只有基线已推进。会话保存失败后，本次运行仍可读到已更新的内存状态，重建会话时以实际保存的基线为准。

## 10. 按日期记录的评审与设计修订

草案按本次确认的补建范围整理。

- 2026-11-10，本会话用户确认设计正文，按当前代码已实现的范围归档。实施与历史验证依据见第 11 节。

## 11. 参考与交接

直接实施记录和历史验证证据

- [F_49 公开描述与私有提示词](../../../feature-impl/F_20260703_member-desc-prompt-split-and-spec-unification.md)
- [F_68 成员身份移出共享前缀](../../../feature-impl/F_20260728_member-identity-out-of-prompt-prefix.md)
- [F_70 团队上下文与会话基线](../../../feature-impl/F_20260729_team-context-into-history.md)

章节背景

- [F_46 机制 A 动态上下文附件](../../../feature-impl/F_20260625_info-layering-attachment-and-inbound-xml.md#机制-a动态-3-section--attachment) 说明早期多个动态 section 分别挂附件的沿革。
- [F_52「D1」](../../../feature-impl/F_20260706_unify-member-roster-and-static-sections.md#d1统一名册--human-标记删-team_hitt_roster)说明统一名册的来源。人类角色边界见 HITT D。

后续调整字段、投递或基线时，按第 6 节的责任与第 8 节的通过条件验证，实际实施和验证记录归关联 F。

### 实施归属补充

- [Team 动态上下文附件](../../../feature-impl/F_20260625_info-layering-attachment-and-inbound-xml.md#机制-a动态-3-section--attachment)。实现源自 F_46 机制 A。现行 `TeamPolicyRail` 投递 `team.context`。

当前实现入口 [team_policy_rail.py](../../../../../openjiuwen/agent_teams/rails/team_policy_rail.py) · [team_context.py](../../../../../openjiuwen/agent_teams/team_context.py)。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../feature-impl/F_20260625_member-context_context-attachment.md#机制-a动态-3-section--attachment`
- `../../../feature-impl/F_20260625_member-context_context-attachment.md`
