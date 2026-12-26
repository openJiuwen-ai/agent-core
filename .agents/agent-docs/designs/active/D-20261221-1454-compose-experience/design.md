---
id: D-20261221-1454-compose-experience
type: D
title: Symphony 编排经验统一路由
slug: compose-experience
status: in-development
stage: active
author: lin-xiaoyu
author_email: xiaoyu.lin.work@outlook.com
reviewers: []
created: 2026-12-21
updated: 2026-12-21
approved-date: 2026-12-21
domain: core
modules: [symphony]
tags: [symphony, routing, skillpack]
scope: 单智能体自动路由、延迟规划和已安装经验的执行边界
related: [SDD-0010, SDD-0013]
files:
  - openjiuwen/symphony/graph_engine.py
  - openjiuwen/symphony/orchestration/contracts.py
  - openjiuwen/symphony/orchestration/routing.py
  - openjiuwen/symphony/orchestration/service.py
---

# Symphony 编排经验统一路由

## 背景与选择

Swarm 曾在主模型前单独调用模型匹配技能包，再由编排工具调用 Core 选择五种策略。两次判断可能重复，且匹配需要一次交互。沿用 SDD-0010 的包格式和成员约束，调整 SDD-0013 草案中自动匹配与确认部分。只查天气时应选择单项能力，完整的按天气制定旅行计划可复用经验。查询、比较技能包不能触发执行。

## 接口与时序

1. 开启发现且未显式选择时，单智能体首轮从本地筛选最多 12 个健康、可见且描述完整的包。包根从普通 Skill 中分离。无候选沿用按需编排。
2. Swarm 传入当前请求、可见能力与 PlanningContext.experiences。Core 的 plan(type="auto", defer_planning=True) 一次比较六种策略。compose_experience 只能选择一个可见 ID，输出 experience_id、理由及 requires_planning=false，不生成图。显式 skill 和 expert 保留原行为。
3. 普通结果用只在请求内传递的 prepared_route 延迟建图。Core 重新检查任务、候选和约束，允许补齐具名规划资料。请求身份或约束变化重新判断。有效经验与普通策略平等竞争，避免每个任务都提前构图。
4. Swarm 对选中的包复核版本、成员和开关，限定当前请求可用范围，先读根说明再调用成员。执行前失效仅回退一次，排除经验。成员开始后失败或版本变化停止，保留已有结果，禁止重新编排或重复副作用。手选与工具权限审批保持独立。模型输出和持久化历史都不能充当执行许可。

## 验证计划

在 Core 和宿主真实入口覆盖各策略、空候选、部分覆盖、范围变化、模型输出修复、并发、中断恢复及版本失效。用相同模型与任务对照改造前后选择、路由次数、Token 和延迟。正常命中只需一次路由，不询问复用、不重新构图。无新配置、包格式、图谱或经验沉淀变更。

## 设计确认

2026-12-21 用户在本会话明确要求按最终方案实施，自动命中后直接执行，保留工具本身的权限审批。

## 实施记录

- [F_20261221_1520_compose-experience](../../../feature-impl/F_20261221_1520_compose-experience.md)
