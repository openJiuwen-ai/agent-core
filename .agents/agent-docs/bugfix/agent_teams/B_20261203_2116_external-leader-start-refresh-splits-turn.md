---
id: B_20261203_2116_external-leader-start-refresh-splits-turn
title: 外部 Leader 启动时单独公告团队上下文，把一次请求拆成两轮
type: B
author: alan_cheng
author_email: chengshuo5@huawei.com
modules:
  - openjiuwen/agent_teams
files:
  - openjiuwen/agent_teams/agent/coordination/handlers/member.py
  - tests/unit_tests/agent_teams/test_team_agent_coordination.py
designs: []
design_note: 收窄既有 REFRESH_TEAM_CONTEXT 公告的适用角色，F_70 的投递契约不变，无需独立设计。
---

# 外部 Leader 启动时单独公告团队上下文，把一次请求拆成两轮

## 现象

团队 Leader 跑在 Claude Code 上时，用户发一条「你好」，Leader 的 CLI 依次收到两条消息、跑了两个周期：
先是只有团队上下文和团队策略的一条（Leader 回复"请告诉我目标"），再是带 `<team-clock>` 的用户消息。
Web 端只呈现了第一个周期的回复。

## 根因

`CoordinationKernel.start` 每次都入队 `REFRESH_TEAM_CONTEXT`，`MemberHandler.on_refresh_team_context` 不分角色地调
`announce_team_context()`，把待发的团队上下文作为一条独立消息发给外部 runtime（F_70 为外部 CLI teammate 设计，
当时 Leader 还不能跑在三方 harness 上）。用户输入几毫秒后到达，只能以 steer 进入已开始的周期，CLI 将其排成第二个周期。

名册变动的公告（`_deliver_external_team_context`）本就只走非 Leader 分支；启动刷新漏了同样的角色限定。

## 修复

`on_refresh_team_context` 对 Leader 直接返回。Leader 总由一条输入唤醒，`ExternalHarnessMemberRuntime.send`
会把待发团队上下文拼在这条输入之前，等价于进程内 Leader 的 tracker 随下一次模型调用搭车投递，不会单独占用一轮。
外部 teammate 的启动刷新不变。

## 回归证据

- 新增 `test_team_agent_coordination.py::test_start_refresh_announces_team_context_to_teammates_only`：
  teammate 收到一条公告，Leader 不收；修复前 Leader 一例失败。
- `pytest tests/unit_tests/agent_teams`：4911 通过。
- 未用真实 CLI 重跑端到端。刷新后历史中 Leader 回复缺失的根因是外部 Leader 缺少收尾 \`answer\`，
  见 B_*_external-leader-reply-never-committed。
