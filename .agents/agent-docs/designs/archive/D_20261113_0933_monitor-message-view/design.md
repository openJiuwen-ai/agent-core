---
id: D-20261113-0933-monitor-message-view
type: D
title: Team Monitor 消息可见性与查询投影
slug: monitor-message-view
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-13'
updated: '2026-11-13'
domain: observability
modules:
- agent-teams
tags: []
scope: Team Monitor 消息可见性与查询投影
files:
- openjiuwen/agent_teams/monitor/team_monitor.py
- openjiuwen/agent_teams/runtime/manager.py
- openjiuwen/agent_teams/monitor/models.py
- openjiuwen/agent_teams/message_template.py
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
path_topic: monitor-message-view
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
---

# Team Monitor 消息可见性与查询投影

## 1. 设计定位与阅读说明

本文依据 agent-core 当前代码补录设计。实施沿革和执行证据见关联 F。 [Monitor and Observability](../../../specs/agent_teams/S_14_monitor-and-observability.md) · [Agent Teams 架构](../../../architecture/agent-teams/architecture.md)

## 2. 总体方案与设计边界

范围限于 Monitor 对外视图，成员流诊断和 OTel 采集由既有设计维护。

## 5. 详细设计

### 同一可见性策略覆盖查询和推送

Monitor 实例持有 `hide_dm`。查询带收件人筛选时启用该开关直接返回空列表，通用查询向 DB 请求广播。事件投影后丢弃定向 `MESSAGE` 并保留 `BROADCAST`，其他事件继续走原白名单或专用队列。 [team_monitor.py](../../../../../openjiuwen/agent_teams/monitor/team_monitor.py) · [manager.py](../../../../../openjiuwen/agent_teams/runtime/manager.py)

### 查询元数据与事件形态

`MessageInfo.from_internal` 透传存储正文。只有原始 meta 为可解析 JSON 对象且有真值 `template` 才返回完整字典，保留扩展字段。标准模板消息可能存空正文，Monitor 仍按原值返回。消息事件载荷只提供标识和收发信息，消费方按需查询。 [models.py](../../../../../openjiuwen/agent_teams/monitor/models.py) · [message_template.py](../../../../../openjiuwen/agent_teams/message_template.py)

## 8. 验证设计与通过条件

以同一组广播、定向消息和非消息事件对比开关两态；查询分别检查合法、损坏、缺少 template 的 meta 和存储正文；确认推送字段形态保持兼容。 [test_team_monitor.py](../../../../../tests/unit_tests/agent_teams/monitor/test_team_monitor.py)

## 10. 评审与设计修订

本次登记为补录草案。历史审批和验收事实以可追溯记录为准。

## 11. 参考与交接

- 实施记录 [Monitor `hide_dm` Switch](../../../features/agent_teams/F_19_monitor-hide-dm-switch.md)。
- 实施记录 [Monitor 透出框架模板消息的 meta](../../../features/agent_teams/F_124_monitor-message-template-meta.md)。
