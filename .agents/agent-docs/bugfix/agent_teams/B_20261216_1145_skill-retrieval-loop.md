---
id: B_20261216_1145_skill-retrieval-loop
title: 成员装配前异步准备检索目录
type: B
author: lin-xiaoyu
author_email: xiaoyu.lin.work@outlook.com
modules: [agent-teams, harness, symphony]
files:
  - openjiuwen/agent_teams/_member_io.py
  - openjiuwen/agent_teams/agent/agent_configurator.py
  - openjiuwen/agent_teams/agent/team_agent.py
  - openjiuwen/agent_teams/harness/native_harness.py
  - openjiuwen/agent_teams/harness/team_harness.py
  - openjiuwen/agent_teams/runtime/manager.py
  - openjiuwen/agent_teams/schema/blueprint.py
  - openjiuwen/agent_teams/spawn/inprocess_spawn.py
  - openjiuwen/agent_teams/tools/team.py
  - openjiuwen/harness/rails/skills/skill_use_rail.py
  - openjiuwen/harness/schema/deep_agent_spec.py
  - openjiuwen/symphony/discovery/directory_toolkit.py
  - openjiuwen/symphony/discovery/skillfs.py
  - openjiuwen/symphony/inventory.py
  - openjiuwen/symphony/tree_engine.py
  - tests/unit_tests/agent_teams/extensions/test_inprocess_member_wiring.py
  - tests/unit_tests/agent_teams/test_team.py
  - tests/unit_tests/harness/test_skill_mount.py
  - tests/unit_tests/symphony/test_runtime_config_integration.py
designs: []
design_note: 基于 JiuwenSwarm 反馈定位的跨仓缺陷，沿用现有装配接口与检索契约。
---

# 成员装配前异步准备检索目录

## 现象与定位

[JiuwenSwarm 8521](https://gitcode.com/openJiuwen/jiuwenswarm/issues/8521) 记录了团队拉起和会话恢复时的心跳停滞。同步成员工厂中执行目录绑定和资产哈希会占用业务循环，建索引和取消时还会同步读取发布锁及索引状态。单独把构建过程放到后台无法覆盖这些入口。

## 处理

允许宿主在同步装配前异步准备成员检索。先完成成员可见性初始化，再交给宿主准备工具，避免首次快照包含未授权技能。成员在交付运行句柄之前取消时撤销启动占位。目录复用仅限同一次初始化的相同目录及扫描策略，禁用和来源按绑定重新应用。检索分页与增量提示在读取同一个 SkillFS 时串行刷新，避免交错发布视图。模型调用仍由宿主循环调度。

## 验证

在 Core 基线 a6ce08b41 上使用 macOS Python 3.12 运行团队、Harness 与 Symphony 定向回归，1478 项通过。覆盖首次权限、成员准备取消后的重试、冷恢复、扫描复用、运行中禁用及构建状态读取线程。宿主接入和 Windows 桌面端验证另行跟踪。
