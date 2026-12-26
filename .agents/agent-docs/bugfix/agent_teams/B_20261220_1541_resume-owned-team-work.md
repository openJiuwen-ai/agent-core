---
id: B_20261220_1541_resume-owned-team-work
title: 团队暂停恢复后原成员未续跑在手任务
type: B
author: "zhanglongmin"
author_email: "zhanglongmin@huawei.com"
modules:
- agent-teams
files:
- openjiuwen/agent_teams/agent/coordination/kernel.py
- openjiuwen/agent_teams/agent/coordination/handlers/task_board.py
- openjiuwen/agent_teams/i18n.py
- openjiuwen/agent_teams/tools/task_manager.py
- tests/unit_tests/agent_teams/agent/test_directed_assignment_notice.py
designs: []
design_note: 本次缺陷修复没有独立 D 文档，依据现有 AgentTeams 规约和 Issue 中的修复决策。
---

# 团队暂停恢复后原成员未续跑在手任务

归档日期 2026-12-20

## 现象与证据

JiuwenSwarm [#8437](https://gitcode.com/openJiuwen/jiuwenswarm/issues/8437) 对应 Core [#2825](https://gitcode.com/openJiuwen/agent-core/issues/2825)。原用例在串行任务开工后暂停，同会话下一条请求收到分段回复，但旧任务链没有继续，600 秒内没有收到恢复轮终帧。另一份本地复现看到团队进入 `resume_from_pause`、新建的天气任务完成，旧串行任务没有继续推进。该本地复现与原用例的会话 ID 不同。

## 根因与修复

暂停关闭了成员运行句柄，任务表仍保留原负责人与 `in_progress`。看板上的 `team.task.paused` 是冻结展示的事件。`resume_paused_round()` 能原地恢复仍保留挂起轮次的 Harness，但团队级冷恢复标记只供 leader 使用。成员重建且仍空闲时，原首启巡视没有重新推动自己名下的执行中任务。

首启时先处理邮箱并尝试已有的轮次恢复，再按负责人查询 `in_progress` 和 `planning`。空闲且没有在途轮次或待确认中断时，向原负责人投递一条续做提醒。对 `planning` 任务，复用任务计划索引里的最新审批状态。未提交或被驳回时提示继续拟订或修订计划，已提交且待审批时等待审批结果。任务状态与负责人保持一致，依赖任务由原机制解锁。自主和计划调度共用这一步。自主模式随后仍巡视可领取的任务，即使成员已在续跑，巡视提示也以非抢占方式排队。计划调度的待开工任务继续由调度器通过邮箱交接。现行契约见 [协调协议](../../specs/agent_teams/S_03_coordination-protocol.md)。

## 验证与遗留

修复版本的恢复与协调回归为 179 项通过、19 项跳过，聚焦复验为 54 项通过。覆盖自主和计划调度成员首启、已在途轮次跳过，以及阻塞任务不被同时推送。本修复从任务层续做，提示成员先检查已有结果。补充启动巡视回归后，恢复与协调相关定向测试为 181 项通过、19 项跳过。新增用例验证在手任务与待领取任务同时存在时，巡视提示仍会投递，忙碌时不会重复发送续跑提示。补充计划阶段恢复后，任务管理和协调相关定向测试为 304 项通过、19 项跳过。两种调度模式均覆盖未提交、待审批和被驳回的计划。精确工具断点恢复未验证。
