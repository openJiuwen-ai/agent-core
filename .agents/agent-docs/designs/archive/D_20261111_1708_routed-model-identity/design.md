---
id: D-20261111-1708-routed-model-identity
type: D
title: 模型组实际路由模型标识
slug: routed-model-identity
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-11'
updated: '2026-11-11'
domain: core
modules:
- llm
- agent-teams
- observability
- harness
module_note: LLM 负责请求级模型标识，Agent Teams、观测及 Harness 分别消费路由信息或隔离探针。
tags:
- model-group
- intelli-router
scope: 模型组实际模型标识与请求、观测、Team 输出和探针边界
related:
- SDD-0019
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
path_topic: routed-model-identity
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
---

# 模型组实际路由模型标识

## 1. 设计定位与阅读说明

本文按 agent-core 当前实现记录模型组从请求级选路到模型身份透出的契约。模型组装配、成员分配及 CLI deployment 投影见[模型组分配 D](../../proposals/D_20260914_team-model-group/design.md)。

## 2. 背景、目标与范围

模型组为成员提供逻辑入口 `*`。实际 deployment 在每次请求发送前确定，故障回退可使同一调用先后尝试多个 deployment。本文覆盖提示词替换、span、用量与名册、切换通知和图像探针的路由状态隔离。

## 3. 设计约束、假设与待决问题

成员分配坐标保持逻辑入口。调用方可在提示词使用 `<routed-model/>`，Core 负责在发送前替换。选路、退避和冷却算法由路由库承担。见[监控与可观测性 S](../../../specs/agent_teams/S_14_monitor-and-observability.md)与[可靠性 S](../../../specs/agent_teams/S_19_reliability-framework.md)。

## 4. 总体方案与设计取舍

实际模型身份在发送时才确定。请求替换、span 更新和团队输出分别消费对应的路由信息。历史模型回填无法表达当前调用的多次尝试，提示词须按每次尝试重新替换。

## 5. 详细设计

### 5.1 请求与观测

路由 adapter 从原消息重新替换占位符，只复制涉及的消息或文本片段。提示词标签优先取 deployment 的 `fallback_tag`，其次为模型名，缺失时保底为 `unknown`。发送前的 `LLM_ROUTE_ATTEMPT` 和取得应答时的 `LLM_ROUTE` 更新同一个调用 span。span 名称和请求模型字段使用 provider 模型名，记录的输入使用组内标签。整次调用失败由 `LLM_CALL_ERROR` 标记。 [路由客户端](../../../../../openjiuwen/core/foundation/llm/model_clients/intelli_router_model_client.py) · [观测回调](../../../../../openjiuwen/extensions/observability/callback_handler.py)

### 5.2 用量、名册与切换通知

Team 流记录被选中的路由。对应 `post_call` 用量快照消费该路由并补模型名和必要的 deployment 字段。缺少对应路由的逻辑入口快照显示组名。名册后台写入跳过连续相同的模型，最多保留最近五条。成员检测到的切换经既有路径通知 Leader。Leader 自身检测到的切换通知搭下一次输入。 [用量与名册](../../../../../openjiuwen/agent_teams/agent/stream_controller.py) · [名册模型历史](../../../../../openjiuwen/agent_teams/tools/member_options.py) · [切换通知](../../../../../openjiuwen/agent_teams/reliability/handler.py)

### 5.3 图像模态探针

探针使用专用 `router_scope`，该字段参与路由缓存键。探针仍使用同组配置，探针失败产生的冷却状态保留在探针路由实例。 [图像探针](../../../../../openjiuwen/harness/image_modality_probe.py) · [路由缓存](../../../../../openjiuwen/core/foundation/llm/model_clients/intelli_router_model_client.py)

## 6. 影响面与实施设计

LLM 负责请求替换和发送事件，观测层负责 span，Agent Teams 负责用量、名册和通知，Harness 负责探针隔离。模型选择配置和成员分配由既有 D 维护。

## 8. 验证设计与通过条件

覆盖正常选路、回退、整次失败、名册历史、未选中路由的用量快照及探针隔离。参考[路由用例](../../../../../tests/unit_tests/core/foundation/llm/test_intelli_router_routed_model.py)、[span 用例](../../../../../tests/unit_tests/extensions/observability/test_llm_route_span.py)与[Team 模型命名用例](../../../../../tests/unit_tests/agent_teams/test_model_group_naming.py)。

## 9. 设计风险与已知限制

没有发送尝试时，span 无法确定实际 deployment。后台写入完成前，名册可暂时落后于流。历史回归和未验证项见原 F。

## 10. 按日期记录的评审与设计修订

本次按当前代码及实现提交 `e5dd53839` 补录。原审批日期未记载。

## 11. 参考与交接

- 直接实施[模型组路由模型的全程命名与可观测 F](../../../feature-impl/F_20261103_0928_model-group-routed-model.md)。
