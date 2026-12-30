---
id: D-20261230-1218-team-completed-trajectory
type: D
title: 团队完成事件与授权轨迹读取
slug: team-completed-trajectory
status: in-development
stage: active
approved-date: 2026-12-30
author: xinyang_bali
author_email: 835397263@qq.com
reviewers: []
created: 2026-12-30
updated: 2026-12-30
domain: core
modules: [agent-teams, events, extension-management, ttse, harness]
files:
  - openjiuwen/agent_teams/extensions/__init__.py
  - openjiuwen/agent_teams/extensions/completion.py
  - openjiuwen/agent_teams/extensions/events.py
  - openjiuwen/agent_teams/agent/team_agent.py
  - openjiuwen/agent_teams/agent/coordination/handlers/team_completion.py
  - openjiuwen/agent_teams/schema/team.py
  - openjiuwen/agent_teams/tools/team.py
  - openjiuwen/extensions/ops_build_handlers/team.py
  - openjiuwen/core/events/builtins/event_types/tool_register.py
  - openjiuwen/agent_evolving/ttse/stores.py
  - openjiuwen/agent_evolving/ttse/dream.py
  - openjiuwen/harness/rails/evolution/manager/modules/ttse.py
  - tests/unit_tests/agent_teams/extensions/test_completion.py
  - tests/unit_tests/agent_evolving/ttse/test_ttse_transaction.py
tags: [team, ttse, extensions]
scope: 团队完成事件与授权轨迹读取
related: []
---

# 团队完成事件与授权轨迹读取

JiuwenSwarm 的 [Team TTSE 系统插件](https://gitcode.com/openJiuwen/agent-plugin/merge_requests/47)需要读取真实模型与工具轨迹。已有团队消息表示通信，不能承担执行证据的语义。新增一个只读 Ops 和一个整轮事件，沿用团队生命周期、根 Trace 和现有 FACT/TIP 归纳。队长临时等待时持续观察成员。拒绝将取消、等待答复和未审核任务当成验收。

回合内先冻结订阅，再异步投递。插件读取需受宿主授权、处理器作用域和过期时间共同限制。多进程写同一经验库时，模型调用在锁外运行，最后合并本地增量，原子替换并写入可查回执。使用并行成员、取消与缺失证据、重复提交及多进程写入进行验证。

参见[开发记录](../../../feature-impl/F_20261230_1218_team-completed-trajectory.md)与[接口契约](../../../specs/agent_teams/S_30_team-completed-trajectory.md)。
