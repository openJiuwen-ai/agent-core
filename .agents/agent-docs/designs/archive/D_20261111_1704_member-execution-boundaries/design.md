---
id: D-20261111-1704-member-execution-boundaries
type: D
title: Team 成员权限与执行隔离
slug: member-execution-boundaries
status: superseded
stage: archive
author: henry hu
reviewers: []
created: '2026-11-11'
updated: '2026-11-13'
archived-date: '2026-11-13'
domain: core
modules:
- agent-teams
tags: []
scope: Team 成员权限与执行隔离
superseded-by: D-20261113-0907-member-paths-and-deliverables
related: []
files: []
path_topic: member-execution-boundaries
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team 成员权限与执行隔离

> 2026-11-13，原草案合并至 [Team 成员执行环境与交付](../D_20261113_0907_member-paths-and-deliverables/design.md)。下文保存合并前正文和验证设计。

## 1. 设计定位与阅读说明

本文记录普通 Team 成员的工具审批与 worktree 隔离。两项能力都由成员登记和启动路径传递配置，各自维护独立的执行约束。

## 2. 背景、目标与范围

成员可按工具规则被允许、拒绝或请求 Leader 审批。需要独立修改代码的原生成员可在单独的 Git worktree 中执行。本文覆盖 agent-core 的登记、约束透传、审批结果消费和工作副本生命周期。宿主的产品开关、远端能力提供及合并操作遵循其各自契约。

## 3. 设计约束、假设与待决问题

团队成员行的 `options` 持久化成员级设置。权限覆盖只允许收紧规则。隔离设置不授予工具访问权限，执行目录可独立于成员私有 workspace。相关契约见 [Team Workspace S](../../../specs/agent_teams/S_13_team-workspace.md)和[Team Tools Contract S](../../../specs/agent_teams/S_08_team-tools-contract.md)。

## 4. 总体方案与设计取舍

成员登记保存收紧规则和 worktree 选项。权限链路按工具请求作出决定，隔离链路在启动时解析目录并在团队收尾时管理工作副本。两者可独立配置和验证。

## 5. 详细设计

### 5.1 成员权限与 Leader 审批

`TeamPermissionRail` 复用权限引擎的 ALLOW、DENY、ASK 判定。启用团队权限时，Core 跳过旧的按工具名挂载 `TeamToolApprovalRail`。完整权限 Rail 由平台装配到团队成员。`TeamApprovalOrchestrator` 将需要审批的请求通知 Leader，并保留中断，等待其处理。`approve_tool` 先写入定向 JSON 消息，再尝试广播事件。消息包含成员及原工具调用所需的标识和审批结果，成员可从已持久化的消息恢复中断。成员级覆盖通过 `narrow_permissions` 收紧，Leader 的会话内批准不写入成员本地的全局许可。 [权限 Rail](../../../../../openjiuwen/agent_teams/rails/team_permission_rail.py) · [审批写入](../../../../../openjiuwen/agent_teams/tools/team.py) · [审批消费](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/message.py) · [收紧规则](../../../../../openjiuwen/agent_teams/security/narrowing.py)

### 5.2 原生成员 worktree

原生成员登记可传 `isolation="worktree"`。装配校验宿主能力，启动时按团队、会话及成员范围查找可复用工作副本，或创建并持久化关联。worktree 供执行目录使用，成员私有 workspace 仍沿原路径。团队正常收尾时，生命周期代码只移除确认无贡献的当前会话副本，并保留有改动、贡献提交、hook 管理或无法核实的副本。显式清理团队走独立的当前会话移除路径。内联调度成员只复用此入口，其开关和任务退场见 [任务图调度 D](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md)。 [成员登记](../../../../../openjiuwen/agent_teams/tools/tool_member.py) · [worktree 生命周期](../../../../../openjiuwen/agent_teams/worktree/lifecycle.py) · [成员路径装配](../../../../../openjiuwen/agent_teams/agent/agent_configurator.py)

## 6. 影响面与实施设计

权限链路依赖成员设置、权限引擎、中断和团队消息。隔离链路依赖成员设置、宿主 worktree 能力和团队收尾。每条链路的实现与验证证据分别归对应 F。

## 8. 验证设计与通过条件

验证成员规则只可收紧，审批消息可按调用标识回到原成员。核对 worktree 启动、匹配复用和团队收尾，以及成员 workspace 独立。参考[收紧用例](../../../../../tests/unit_tests/agent_teams/test_permission_narrowing.py)、[worktree 用例](../../../../../tests/unit_tests/agent_teams/test_spawn_manager_worktree.py)及[目录隔离用例](../../../../../tests/unit_tests/agent_teams/agent/test_worktree_context_isolation.py)。

## 9. 设计风险与已知限制

宿主未装配完整权限 Rail 或未提供 worktree 能力时，分别受该入口的装配与校验边界约束。历史 F 的验证只证明其记录的环境和用例。

## 10. 按日期记录的评审与设计修订

本次依据当前代码补录，未补记原审批或验收日期。

## 11. 参考与交接

- 直接实施 [成员权限系统 F_38](../../../features/agent_teams/F_38_team-permission-system.md)。
- 直接实施 [成员 worktree 隔离 F_38](../../../features/agent_teams/F_38_team-teammate-worktree-isolation-agenttool.md)。
- [调度内联成员隔离 F 的「决策」](../../../feature-impl/F_20261022_2319_inline-member-worktree-isolation.md#决策)说明调度工具如何复用成员隔离入口。
