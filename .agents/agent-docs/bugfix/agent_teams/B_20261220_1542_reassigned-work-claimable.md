---
id: B_20261220_1542_reassigned-work-claimable
title: 执行中任务改派后替补未开工
type: B
author: "zhanglongmin"
author_email: "zhanglongmin@huawei.com"
modules:
- agent-teams
files:
- openjiuwen/agent_teams/tools/task_manager.py
- openjiuwen/agent_teams/tools/database/task_dao.py
- openjiuwen/agent_teams/tools/tool_task.py
- tests/unit_tests/agent_teams/agent/test_directed_assignment_notice.py
- tests/unit_tests/agent_teams/agent/test_team_scheduler.py
- tests/unit_tests/agent_teams/test_task_manager.py
- tests/unit_tests/agent_teams/test_hitt.py
designs: []
design_note: 本次缺陷修复没有独立 D 文档，依据现有 AgentTeams 规约和 Issue 中的修复决策。
---

# 执行中任务改派后替补未开工

归档日期 2026-12-20

## 现象与证据

JiuwenSwarm [#8482](https://gitcode.com/openJiuwen/jiuwenswarm/issues/8482) 对应 Core [#2824](https://gitcode.com/openJiuwen/agent-core/issues/2824)。Trace `5f1e1e24c75172e08ef9c539027b7c18` 显示，03:46:43.456 将 `analysis-async-context` 改派给替补，03:46:48 才开始关停原成员，替补到 03:47:06.705 才就绪。替补没有执行 span，成稿任务仍被依赖阻塞。客户端收到 2080 帧后，等待终帧超时。

## 根因与修复

原实现只有在旧负责人已退出时才把任务改成定向 `pending`。本次先改派、后关停，任务保留 `in_progress`。替补启动前错过了瞬时 `TASK_CLAIMED`，而自主模式的首启巡检只看 `pending`。同批环境中，先关停、后改派的对照任务走定向 `pending`，替补启动后成功开工。

执行中的任务实际换人时，改为一次原子更新写入 `pending + 新负责人`，保留任务 ID、正文和依赖。在线与晚启动成员走同一套开工规则。自主模式由新负责人领取，计划调度由调度器开工。继续发定向撤回和指派事件，任务不会成为公开可领取任务。自主模式下的在队人类负责人仍由现有自动开工路径接手。

现行契约见 [团队工具](../../specs/agent_teams/S_08_team-tools-contract.md) 和 [协调协议](../../specs/agent_teams/S_03_coordination-protocol.md)。历史 [B_06](B_06_scheduled-reassign-active-task-handoff-gap.md) 记录了计划调度的邮箱补交接，仍适用于已经开工但尚未收到交接的任务。

## 验证与遗留

修复版本的定向回归为 357 项通过，覆盖晚启动替补、计划调度和人类任务接手。原 Gateway 端到端超时用例未重跑，后续应验证依赖任务和请求终帧。
