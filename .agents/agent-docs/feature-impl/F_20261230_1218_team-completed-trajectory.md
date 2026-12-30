---
id: F_20261230_1218_team-completed-trajectory
type: F
title: 团队完成事件与授权轨迹读取
author: xinyang_bali
author_email: 835397263@qq.com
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
designs: [D-20261230-1218-team-completed-trajectory]
---

# 团队完成事件与授权轨迹读取

参见[方案](../designs/active/D-20261230-1218-team-completed-trajectory/design.md)及[接口契约](../specs/agent_teams/S_30_team-completed-trajectory.md)。

本仓负责通用完成事件、授权快照以及经验库的并发写入保护。JiuwenSwarm 负责宿主授权，[agent-plugin !47](https://gitcode.com/openJiuwen/agent-plugin/merge_requests/47) 提供独立系统插件。仅在生命周期认定团队完成的路径投递，使用本次订阅开始后的任务状态判定 accepted。按主体独立还原消息，再按时间归并，避免跨成员配对重复调用 ID。轨迹不进入团队通信存储。

外部快照可携带 ttse_role_note 与 ttse_receipt。角色指引随 capabilities 进入真实归纳请求。每份回执在独立内存区完成归纳，禁止临时索引落到进程工作目录。多进程合并以相同文本的出现序号区分 Dream 保留的重复行。

## 验证

在基于 2923f35ee 与 JiuwenSwarm da1bee8acb 的配套开发版本上，回放两轮团队任务的 77、73 个 span，分别匹配 39、37 对工具调用和结果，三方均生成独立回执。

同步 develop 到 e54f70a36 后，573 项定向测试通过，覆盖事件与工具注册、跨成员同名调用标识、轨迹缺失、暂停、完成判定、TTSE 存储与归纳。使用配套的 JiuwenSwarm f2eeee6d06 加载 team-ttse 扩展，6 个处理器均注册成功，启停、重载和卸载通过。
