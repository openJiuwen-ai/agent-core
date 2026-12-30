---
id: D-20261113-0933-desktop-delegation
type: D
title: Harness 桌面委派与续跑
slug: desktop-delegation
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-13'
updated: '2026-11-13'
domain: harness
modules:
- subagents
tags: []
scope: Harness 桌面委派与续跑
files:
- openjiuwen/harness/tools/subagent/task_tool.py
- openjiuwen/harness/subagents/cua_agent.py
- openjiuwen/harness/tools/cua/desktop_tools.py
- openjiuwen/harness/tools/cua/rails.py
- openjiuwen/harness/security/permission_engine/core.py
related: []
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-11-13'
  basis: 本会话用户确认按 agent-core 已实现范围归档；归档日期为本次管理操作，不补录历史审批或验收，原实施和验证记录保留其历史基线。
path_topic: desktop-delegation
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
---

# Harness 桌面委派与续跑

## 1. 设计定位与阅读说明

本文依据 agent-core 当前代码补录设计。实施沿革和执行证据见关联 F。 [S_18 SubAgent 预设与生命周期](../../../specs/harness/S_18_subagents-and-lifecycle.md) · [S_05 工具契约](../../../specs/harness/S_05_tools-contract.md) · [S_04 Rails 契约](../../../specs/harness/S_04_rails-contract.md) · [S_08 安全引擎](../../../specs/harness/S_08_security-engine.md)

## 2. 总体方案与设计边界

后端与 OS 会话权限由运行宿主提供。该设计的目标是原生桌面委派，Browser 自动化使用自己的执行契约。

## 5. 详细设计

### 委派、时间预算与恢复

TaskTool 为桌面任务使用独立子会话。超时时先在工具硬超时前结算可续跑结果，保存任务 ID、最后状态与恢复提示；最后动作可能已发生但仍未确认，续跑先重新观察，再选择下一步。独立委派不会自动复用历史任务。 [task_tool.py](../../../../../openjiuwen/harness/tools/subagent/task_tool.py) · [cua_agent.py](../../../../../openjiuwen/harness/subagents/cua_agent.py)

### 窗口、用户接管与可见能力

桌面工具使用窗口截图坐标，按当前窗口和缩图或 zoom 信息换算。前台切换失败时拒发输入。能力集合决定工具是否注册，接管 Rail 可按配置暂停动作并等待用户空闲。截图保留、缩图和历史卸载分别限制模型可见内容。 [desktop_tools.py](../../../../../openjiuwen/harness/tools/cua/desktop_tools.py) · [rails.py](../../../../../openjiuwen/harness/tools/cua/rails.py) · [cua_agent.py](../../../../../openjiuwen/harness/subagents/cua_agent.py)

### 权限边界

调用方显式传权限配置时，桌面代理追加本地规则。配置启用时宿主需要提供可处理确认的入口；缺少确认能力时不可把等待确认视为已授权。由权限引擎和宿主决定许可，与截图坐标和任务预算分离。 [cua_agent.py](../../../../../openjiuwen/harness/subagents/cua_agent.py) · [core.py](https://gitcode.com/openJiuwen/agent-core/blob/65dda8dc425bffde157565e60172018c5df4d6ff/openjiuwen/harness/security/permission_engine/core.py)

## 8. 验证设计与通过条件

使用假桌面后端覆盖坐标转换、前台失败、用户接管和能力集合；用超时模拟确认返回同任务续跑依据，并观察恢复时重新检查窗口。对启用权限的委派验证允许、询问与拒绝。 [test_cua_agent.py](../../../../../tests/unit_tests/harness/test_cua_agent.py)

## 10. 评审与设计修订

本次登记为补录草案。历史审批和验收事实以可追溯记录为准。

## 11. 参考与交接

- 实施记录 [cua_agent desktop subagent](../../../feature-impl/F_20261014_cua-desktop-subagent.md)。
