---
id: D-20261111-1712-tool-assembly-and-policy
type: D
title: Team 工具装配与准则披露
slug: tool-assembly-and-policy
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-11'
updated: '2026-11-11'
domain: core
modules:
- agent-teams
tags:
- team-tools
- team-policy
scope: Team 模式、工具门控与 Leader 准则投递和恢复
related:
- D-20261109-2345-member-startup
- SDD-0015
files: []
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-11-11'
  basis: 本会话用户确认按 agent-core 已实现范围归档；归档日期为本次管理操作，不补录历史审批或验收，原实施和验证记录保留其历史基线。
path_topic: tool-assembly-and-policy
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
---

# Team 工具装配与准则披露

## 1. 设计定位与阅读说明

本文记录 agent-core 如何根据团队模式、成员角色与能力装配协作工具，以及 Leader 何时收到对应的协作准则。现行接口与字段由 [Team Tools Contract S](../../../specs/agent_teams/S_08_team-tools-contract.md) 和 [Prompts & Rails S](../../../specs/agent_teams/S_09_prompts-and-rails.md) 维护。

## 2. 背景、目标与范围

普通预置成员可以与运行时扩员共存。固定名册需要显式选择。工具可见性随角色、调度方式与能力变化，同时协作入口在渐进暴露开启时仍需可直达。Leader 的准则应匹配当前团队，在完整压缩后也能继续使用。

## 3. 设计约束、假设与待决问题

工具存在性由装配确定。渐进暴露控制已经装配的工具如何展示。动态成员的登记和启动见[成员登记与启动 D](../D_20261109_2345_member-startup/design.md)，任务图事务见[任务图调度 D](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md)。

## 4. 总体方案与设计取舍

先解析团队模式并根据角色生成候选工具，再应用能力、生命周期和名册限制。TeamToolRail 注册可用工具并补充缺省 DIRECT。Leader 准则按建队入口投递，在需要时从历史原文恢复。

## 5. 详细设计

### 5.1 团队模式与工具选型

显式 `team_mode` 优先。未指定时，有普通预置成员派生 `hybrid`，只有主动或被动人类成员、Bridge 或空名册则派生 `default`。显式 `predefined` 排除扩员工具。工厂按 Leader、人类成员或其他成员的允许集选型，普通成员工具集再按 `dispatch_mode` 选择。HITT、Bridge、群聊等门控分别决定对应工具是否出现。

角色拆分使原生队友、人类和 Bridge 各有自己的工具契约。早期独立的外部 CLI 扩员入口已收敛到 `spawn_teammate` 的 `cli_agent` 分支，外部运行细节由[外部成员运行时 S](../../../specs/agent_teams/S_27_external-harness-member-runtime.md)维护。公开 `desc` 与成员私有 `prompt` 按各工具的 schema 和名册投影处理。 [团队模式与装配](../../../../../openjiuwen/agent_teams/agent/agent_configurator.py) · [工具工厂](../../../../../openjiuwen/agent_teams/tools/tool_factory.py)

### 5.2 渐进暴露中的 DIRECT

TeamToolRail 在注册已经通过门控的协作工具之前，为尚无显式暴露声明的卡片补 `DIRECT`。显式暴露方式优先。该步骤既不会补回被角色或能力排除的工具，也不会改变外部 provider 的命名方式。 [TeamToolRail](../../../../../openjiuwen/agent_teams/rails/team_tool_rail.py)

### 5.3 Leader 准则披露与恢复

Leader 自建团队时，系统提示保留启动引导，`build_team` 的成功工具结果按团队模式、调度模式和能力披露协作准则。框架已建队时移除 `build_team`，准则通过首个输入中的 `<team-policy>` 块交付。完整压缩从工具结果或该块恢复原文。原准则已在保留消息中时跳过重注入。 [建队工具](../../../../../openjiuwen/agent_teams/tools/tool_team.py) · [策略 Rail](../../../../../openjiuwen/agent_teams/rails/team_policy_rail.py) · [压缩重注入](../../../../../openjiuwen/core/context_engine/processor/compressor/util.py)

## 6. 影响面与实施设计

配置装配负责模式与工具排除，工厂负责工具形态及能力门控，TeamToolRail 负责注册暴露方式。策略 Rail、建队工具和上下文压缩器协作保存 Leader 收到的准则。

## 8. 验证设计与通过条件

覆盖普通预置名册派生、固定名册扩员排除、HITT 与 Bridge 门控、显式暴露优先、两种建队入口以及完整压缩原文恢复。参考[名册用例](../../../../../tests/unit_tests/agent_teams/test_predefined_team.py)、[工具变体用例](../../../../../tests/unit_tests/agent_teams/tools/test_tool_variants.py)、[工具 Rail 用例](../../../../../tests/unit_tests/agent_teams/rails/test_team_tool_rail.py)及[完整压缩用例](../../../../../tests/unit_tests/core/context_engine/test_full_compact_processor.py)。

## 9. 设计风险与已知限制

工具命名、角色门控和披露内容都需随装配契约调整。完整压缩恢复依赖历史中的原准则存在，缺失时不会凭空重建。

## 10. 按日期记录的评审与设计修订

本次按当前代码补录，保留各 F 的历史行为与验证证据。

## 11. 参考与交接

- 直接实施 [F_08 团队模式派生](../../../features/agent_teams/F_08_default-team-mode-hybrid.md)。
- 直接实施 [F_26 按角色拆分扩员工具](../../../features/agent_teams/F_26_spawn-tools-split-by-role.md)。
- 直接实施 [F_123 渐进暴露下保持协作工具直达](../../../features/agent_teams/F_123_team-tools-direct-under-progressive-exposure.md)。
- 直接实施 [F_76 Leader 准则披露](../../../features/agent_teams/F_76_leader-progressive-policy-disclosure.md)。
- [F_17「决策」](../../../features/agent_teams/F_17_spawn-member-visibility-contract.md#决策)记录旧工具文案的公开和私有字段说明。
- [F_57「决策」第 1、2、4 项](../../../features/agent_teams/F_57_tool-variants-and-templated-descriptions.md#决策)记录本设计的构造期变体与文案模板。任务图同事务落库另见调度 D。
- [F_114「划定区域」](../../../features/agent_teams/F_114_team-tool-namespace-declaration.md#采用划定区域--两处互不引用的声明)用于说明外部 CLI 中团队工具与内置工具的命名提示。

### 实施归属补充

- [spawn_member — Public / Private Visibility Contract in Tool Description](../../../features/agent_teams/F_17_spawn-member-visibility-contract.md)。工具描述和参数说明暴露公开 `desc` 与私有 `prompt` 的边界，当前名册与身份上下文分别消费。
- [F_114 团队工具的命名空间声明：裸名归谁](../../../features/agent_teams/F_114_team-tool-namespace-declaration.md)。团队工具区域声明和外部 CLI 提示词命名。Claude MCP 和 Codex Dynamic Tools 的后端形态按现行 Provider 契约分别解释。
- [Tool Variants + Templated Descriptions（dispatch_mode 进入工具装配）](../../../features/agent_teams/F_57_tool-variants-and-templated-descriptions.md)。构造期按角色与调度模式选择工具形态、渲染描述以及外部装配入口。任务图原子落库的原始第 3 项和对应验证见 [F_55](../../../features/agent_teams/F_55_create-task-atomic-graph-and-depended-by-contract.md)。

当前实现入口 [tool_factory.py](../../../../../openjiuwen/agent_teams/tools/tool_factory.py) · [cn.py](../../../../../openjiuwen/agent_teams/tools/locales/cn.py) · [options.py](../../../../../openjiuwen/harness_providers/claudecode/options.py) · [options.py](../../../../../openjiuwen/harness_providers/codex/options.py)。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../implementation-records/F_20260708_team-task-graph-scheduling_create-task-atomic-graph-and-depended-by-contract.md#3-assignee-与任务图同一事务落库`


### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_57_tool-variants-and-templated-descriptions.md · 元信息](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/.agents/agent-docs/features/agent_teams/F_57_tool-variants-and-templated-descriptions.md#%E5%85%83%E4%BF%A1%E6%81%AF)。
