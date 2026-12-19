---
id: D-20261111-1704-progress-events
type: D
title: SwarmFlow 验证与 Fork 进度事件
slug: progress-events
status: superseded
stage: archive
author: henry hu
reviewers: []
created: '2026-11-11'
updated: '2026-11-13'
archived-date: '2026-11-13'
domain: core
modules:
- swarmflow
tags: []
scope: SwarmFlow 验证与 Fork 进度事件
superseded-by: D-20261113-0933-orchestration-and-worker
related:
- SDD-0017
- SDD-0014
files: []
path_topic: progress-events
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# SwarmFlow 验证与 Fork 进度事件

> 2026-11-13，本设计已并入[现行进度事件章节](../D_20261113_0933_orchestration-and-worker/design.md#验证与-fork-进度事件)。下文保留合并前方案及验证条件。

## 1. 设计定位与阅读说明

本文维护 SwarmFlow 验证轮次和 Fork 关系在 agent-core 进度流中的结构化表达，以及引擎到团队事件的字段桥接。

## 2. 背景、目标与范围

调用方需要在同一进度流内关联一轮验证的开始、票据与结果，并能按稳定标识找到 Fork 子会话的父会话。验证投票策略和会话上下文捕获由各自 D 维护。消费端如何展示进度由消费方决定。

## 3. 设计约束、假设与待决问题

引擎事件保持业务无关。Team 事件桥接显式传递字段。可选字段只在对应事件上填充，并保留历史事件名的兼容语义。参见 [Engine S](../../../specs/agent_teams/S_18_swarmflow-engine-and-worker.md)。

## 4. 总体方案与设计取舍

验证复用既有进度通道，每轮发送开始与完成事件，完成时聚合票据。Fork 复用子会话的开始事件，通过父成员标识表示关系。两类事件均由同一桥接层投影到 Team 进度事件。

## 5. 详细设计

### 5.1 验证轮次

`VERIFY_STARTED` 在 reviewer 扇出前给出验证节点 ID、reviewer 标签、角色和阈值。`VERIFY_COMPLETED` 给出同一验证节点 ID、结论和逐票摘要。缺失或无效投票仍保留对应 reviewer 的投票状态。旧 `verify_settled` 名称用于兼容旧消费者。判定算法由 [SwarmFlow 验证原语 D](../../proposals/D_20260826_swarmflow-verify-primitive/design.md) 维护。 [原语](../../../../../openjiuwen/agent_teams/workflow/engine/primitives.py) · [进度事件](../../../../../openjiuwen/agent_teams/workflow/engine/progress.py)

### 5.2 Fork 关系及 Team 桥接

子会话开始事件的 `parent_session_id` 取父会话保留的成员名，可与父会话 `AGENT_STARTED` 事件的 `member_name` 对齐。同 label 的会话仍可区分。历史 F 记录的 label 是旧实现。Team 桥接逐字段传递父标识、验证 ID、阈值、投票等数据。上下文捕获与回退由 [SwarmFlow 会话 Fork D](../../active/D_20260817_swarmflow-session-fork/design.md) 维护。 [Team 事件桥接](../../../../../openjiuwen/agent_teams/workflow/tool_swarmflow.py) · [Team 事件结构](../../../../../openjiuwen/agent_teams/schema/events.py)

## 6. 影响面与实施设计

脚本原语负责发出语义事件，进度模型承载字段，Team 工具转换事件供调用方消费。

## 8. 验证设计与通过条件

核对每轮开始和完成顺序、验证 ID、票据对应关系，以及普通会话和 Fork 子会话的父标识。使用[进度事件用例](../../../../../tests/unit_tests/agent_teams/workflow/test_verify_fork_progress_events.py)作为既有验证入口。

## 9. 设计风险与已知限制

同 label 会话必须用会话标识关联。历史记录保留当时的 label 方案，当前契约以代码和本节为准。

## 10. 按日期记录的评审与设计修订

本次依据当前代码补录，原实施验证保留在 F。

## 11. 参考与交接

- 直接实施 [F_100 验证与 Fork 进度事件](../../../features/agent_teams/F_100_swarmflow-verify-fork-progress-events.md)。

### 关联设计补充

- [SwarmFlow 编排与单次 Worker 执行](../D_20261113_0933_orchestration-and-worker/design.md)。
