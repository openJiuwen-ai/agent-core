---
id: B_20261130_1717_group-mentions-reject-leader
title: 群聊 mentions 与 notify_group_member 禁止唤醒内部 team-leader
type: B
author: weichenhao
author_email: weichenhao3@huawei.com
modules:
  - openjiuwen/agent_teams/group_chat
  - openjiuwen/agent_teams/tools
files:
  - openjiuwen/agent_teams/group_chat/handler.py
  - openjiuwen/agent_teams/tools/team.py
  - tests/unit_tests/agent_teams/test_group_conversation.py
  - tests/unit_tests/agent_teams/test_group_notification.py
designs: []
design_note: 无独立 D：日常明确缺陷修复，遵循群聊模式下 team-leader 为内部宿主协调者、不作为可见群成员被公开 @ 或通知唤醒的既有契约。
---

# 群聊 mentions 与 notify_group_member 禁止唤醒内部 team-leader 修复记录

## 现象与影响

在群聊会话中，外部 CLI 成员（如 Claude Code）调用 `group_send_message` 时在 `mentions` 中传入 `team-leader`。`post_message` 未拒绝 `TeamRole.LEADER`，消息入库并广播后唤醒了内部 `team-leader`；`team-leader` 在宿主侧轮次校验失败（`The trigger is not a persisted user message.`），导致群聊顶部弹出错误横幅。

## 关联设计与当前契约

无独立设计文档。群聊模式下 `team-leader` 仅承担宿主侧协调与成员拉起职责，不属于可见群成员名册，也不拥有 `group_send_message` 工具，不应被 `mentions` 或 `notify_group_member` 唤醒。

## 根因与修复决策

- **根因**：`post_message` 在校验 `mentions` 时只跳过 `"user"` 并过滤 `passive_human` / `host_managed`，未拒绝 leader；`notify_group_member` 同样未排除 leader。此外，`build_team` 注册 leader 时调用 `spawn_member` 未传 `role=`，落库 `role` 为默认 `"teammate"`，真实 leader 身份由 `team_info.leader_member_name` 承载，因此仅判 `role == TeamRole.LEADER.value` 无法拦截线上真实 leader 行。
- **修复**：
  1. 在 `openjiuwen/agent_teams/group_chat/handler.py` 的 `post_message` 中从 `team_info` 读取 `leader_member_name`，使用双条件 `target.role == TeamRole.LEADER.value or (leader_member_name and name == leader_member_name)` 拒绝 leader 被 `@`，抛出 `ValueError(f"Group leader cannot be mentioned: {name}")`；
  2. 在 `openjiuwen/agent_teams/tools/team.py` 的 `notify_group_member` 中结合 `resolve_leader_member_name()` 与角色集合做双条件拒绝；
  3. 单测改为走真实 `build_team(...)` 注册路径，显式断言落库 leader 行 `role == "teammate"`，并以 `resolve_leader_member_name()` 触发断言。
- **拒绝的备选**：静默忽略 `mentions` 中的 `team-leader` —— 静默吞掉会让调用方误以为已成功通知，显式抛错能让模型立即修正重发；只改 `build_team` 写入 `role="leader"` 而不判 `leader_member_name` —— 无法兼容存量团队行。

## 回归证据与适用范围

- 环境：macOS，Python 3.11.14（使用兼容 venv 执行 `pytest`）
- 执行命令：`PYTHONPATH=/Users/weichenhao/PycharmProjects/agent-core /Users/weichenhao/PycharmProjects/jiuwenclaw/.venv/bin/pytest tests/unit_tests/agent_teams/test_group_conversation.py tests/unit_tests/agent_teams/test_group_notification.py tests/unit_tests/agent_teams/test_group_chat_integration.py -q`
- 结果：94 passed（包含基于真实 `build_team` 路径的 `test_group_mentions_reject_leader` 与 `test_build_team_leader_with_default_teammate_role_cannot_be_notified`）。
- 未验证范围：未在本机跑 Windows 端到端群聊实机联调；`agent-core` 本地 `.venv` 存在 `opentelemetry` 版本冲突（`ImportError: _ExtendedAttributes`），故通过 `jiuwenclaw/.venv` 配合 `PYTHONPATH` 运行。

## 防错模式与资料同步

本修复与 `jiuwenclaw` 侧 `B_20261130_1717_group-turn-member-mentions` 配套落地；已完成本仓 bugfix 归档与索引同步。

## 遗留与后续

无。
