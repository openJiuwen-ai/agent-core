---
id: D-20261111-1704-plan-and-approval
type: D
title: Team 计划与成员审批
slug: plan-and-approval
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-11'
updated: '2026-11-11'
domain: core
modules:
- agent-teams
tags: []
scope: Team 计划与成员审批
related:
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
path_topic: plan-and-approval
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
related_sources:
- id: jiuwenswarm/team_plan_design
  path: ../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/team_plan_design.md
---

# Team 计划与成员审批

## 1. 设计定位与阅读说明

本文按 agent-core 的当前代码补录 Leader 规划与成员任务计划两条链路。现行接口由 [Team Plan S](../../../specs/agent_teams/S_17_team-plan.md) 维护。

## 2. 背景、目标与范围

用户请求可让真实 Leader 先规划。团队执行过程中，成员又可能需要提交与具体任务绑定的计划，由 Leader 决定是否开始执行。两条链路可独立启用。宿主如何选择产品模式、配置 Profile 或挂载用户审批界面属于调用方职责。

## 3. 设计约束、假设与待决问题

`enable_team_plan` 只影响 Leader 初始规划。`teammate_mode` 独立控制成员计划门禁。任务开工、依赖与验证结算仍由 [任务图调度 D](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md) 维护。

## 4. 总体方案与设计取舍

Leader 复用单 Agent 的规划工具与状态。成员提交 Markdown 文件，Core 保存快照和版本索引，通过任务事件与团队消息交给 Leader。任务状态由数据库控制，计划版本和审批决定由索引记录，计划正文只有 Markdown 一份。历史 F 记录了临时规划 Agent 和独立运行时审批等待器的备选及排除依据。

## 5. 详细设计

### 5.1 Leader 规划

`TeamHarness.start()` 先准备共享团队会话标识的子 Session 并启动 `NativeHarness`。开启配置的 Leader 每个 `TeamHarness` 实例只执行一次初始化检查，当前模式未进入 `plan` 时才切换。Core 普通文本投递和单 Agent 的已有中断走各自入口。 [TeamHarness](../../../../../openjiuwen/agent_teams/harness/team_harness.py) · [TeamRuntimeManager](../../../../../openjiuwen/agent_teams/runtime/manager.py)

### 5.2 成员任务计划

`submit_plan` 接收任务、文件路径和可选版本号。它校验成员模式、任务状态、承担者、版本唯一性及文件。可认领的 `PENDING` 任务转 `PLANNING`，已由调用者持有的 `PLANNING` 或 `IN_PROGRESS` 保持状态。随后保存 Markdown 快照、更新索引、发布请求事件，并通知 Leader。

`approve_plan` 只处理有承担者的 `PLANNING` 任务。它按 `plan_id` 校验最新待审版本及快照文件。批准以条件更新进入 `IN_PROGRESS`，拒绝保留 `PLANNING` 并要求以新版本重提，两条分支均记录决定和发布响应。已开工的任务可以记录计划，提交本身不会重新进入审批门禁。 [任务管理器](../../../../../openjiuwen/agent_teams/tools/task_manager.py) · [任务 DAO](../../../../../openjiuwen/agent_teams/tools/database/task_dao.py)

## 6. 影响面与实施设计

Leader 启动和成员计划审批共用团队运行环境，分别维护会话模式与任务状态。任务状态变更和文件索引是不同写入步骤，文档仅承诺各自代码中的校验和条件更新。

## 8. 验证设计与通过条件

覆盖 Leader 每实例初始化一次、成员提交后等待审批、拒绝后新版本重提、批准后开工及无效版本拒绝。既有用例见 [运行时用例](../../../../../tests/unit_tests/agent_teams/test_runner_team_runtime.py)和[任务计划用例](../../../../../tests/unit_tests/agent_teams/test_task_manager.py)。

## 9. 设计风险与已知限制

审批依赖已写入的计划快照。缺失快照时必须拒绝审批。已开工时的计划记录只用于保留计划信息。

## 10. 按日期记录的评审与设计修订

本次依据当前代码补录。原实施验证见历史 F，原设计审批日期未记载。

## 11. 参考与交接

- 直接实施 [F_21 Team.plan 团队计划模式](../../../features/agent_teams/F_21_team-plan.md)。
- 背景 [F_59「两个对称闸」](../../../features/agent_teams/F_59_condition-named-task-state-machine-with-verify-gate.md#两个对称闸)说明任务状态机与计划闸的沿革。


### 可读的旧格式关联原稿

这些原稿保持原文件形态，以直接链接定位。

- [jiuwenswarm/team_plan_design](../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/team_plan_design.md)
