---
id: S_30_team-completed-trajectory
type: S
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
---

# 团队完成事件与授权轨迹读取

team.completed 是整轮完成的通知。输入 TeamCompletedInput 包含 team_name、session_id、round_id、completion_reason、accepted 和 snapshot_id。round_id 为一次订阅的独立标识。完成原因取 completed 或 not_accepted。团队需经已有空闲、消息、任务、必要审核和中断检查，并且至少一个本轮变更的任务已完成，所有本轮变更的任务均为 completed 才能验收。单个任务更新、临时回答和暂停不构成完成。没有完整授权记录时 snapshot_id 为空。

在当前受管处理器内使用 await ops.team.trajectory(snapshot_id=...)。可选 team_role 取 leader 或 member，member_name 限定成员。可另传 team_name、session_id 和 round_id 做一致性校验。limit 默认 50，范围 1 到 200，cursor 只能用于同一身份、快照及筛选条件。返回 TeamTrajectoryPage，items 中每条包含 round_id、subject_id、member_name、team_role、sequence 及 message。next_cursor 为空时结束。消息以独立副本返回。订阅只读根 Trace 内的模型和工具 span，先按 subject_id 拆分再配对 tool_call_id。未配对的主体跳过。

宿主缺省拒绝读取。快照随事件分发结束失效，最长 120 秒。宿主检查调用者身份、代次、团队、主体、工作区及隐私限制。插件需在回调内取完分页，后续不得重用 Ops。ops.team.message、ops.team.messages 和 ops.session.messages 语义保持原状。
