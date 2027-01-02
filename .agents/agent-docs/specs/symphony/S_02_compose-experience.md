---
id: S_02_compose-experience
title: 自动路由中的编排经验与请求内续规划
type: S
author: lin-xiaoyu
author_email: xiaoyu.lin.work@outlook.com
modules: [symphony]
files:
  - openjiuwen/symphony/__init__.py
  - openjiuwen/symphony/graph_engine.py
  - openjiuwen/symphony/orchestration/__init__.py
  - openjiuwen/symphony/orchestration/contracts.py
  - openjiuwen/symphony/orchestration/routing.py
  - openjiuwen/symphony/orchestration/service.py
  - tests/unit_tests/symphony/test_task_tier_routing.py
  - openjiuwen/symphony/README.md
---

# 自动路由中的编排经验与请求内续规划

设计依据为 D-20261221-1454-compose-experience。入口为 SymphonyGraphEngine.plan 和 OrchestrationService.plan。两个参数仅适用于 type=auto。显式 skill、expert 仍按各自规划器执行。

## 可见能力与决策

宿主通过 PlanningContext.experiences 提供当前可用的 RoutingExperience。每项包含唯一 id、名称与描述、至少两个不同成员的 ID，以及适用、排除、所需输入、预期输出和副作用五段摘要。宿主应确保候选可用，摘要不携带执行步骤和凭据。成员须在宿主可见技能内，禁用包、禁用成员、成员缺失、无法满足必选能力的候选排除。显式候选限制按组合 ID 匹配。包根从普通技能中分离。Core 保留前 12 个合格组合，单项序列化超出 4096 字符则整项跳过。

模型一次比较主智能体直接回答、单项能力、能力工作流、经验复用、单专家和多专家。没有合格组合时保留原五策略。仅完整覆盖的执行请求可以选择 compose_experience，此时 experience_id 必须命中一个合格组合，其他能力 ID 及缺失输入列表为空，requires_planning=false，无图。其他策略不能携带经验 ID。结构错误沿用一次纠正预算，模型失败与取消向上传播。

## 请求内延迟规划

defer_planning=True 在准备任何图之前返回 execution_route。非经验策略且 request_id 非空时，结果属性 prepared_route 含本轮 PreparedRoute。字典与 to_dict() 不包含该属性。宿主保留对象，续调 plan 时通过同名参数传回；不可传普通字典或把对象用作执行许可。

任务原文、请求身份、可见能力及约束、已有具名资料保持一致时，允许补充输入并省略已比较的经验。复用时发出 route_reused，继承已用重判次数，仅需要图的策略进入规划器。条件变化时重新路由。已执行的副作用由宿主管理，Core 不保存跨请求决策或签发执行授权。
