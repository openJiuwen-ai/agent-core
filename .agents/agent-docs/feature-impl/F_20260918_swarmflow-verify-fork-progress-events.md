---
title: Swarmflow verify/fork 结构化进度事件（VERIFY_STARTED/COMPLETED + fork 父标识）
author: hwxiajing
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: F_100_swarmflow-verify-fork-progress-events
type: F
modules:
- openjiuwen/agent_teams
files: []
designs: null
design_note: 历史设计关联待核实，不等同于没有关联设计
author_email: xiajing22@huawei.com
path_date: '2026-09-18'
path_topic: swarmflow-verify-fork-progress-events
path_date_note: 原稿 .agents/agent-docs/features/agent_teams/F_100_swarmflow-verify-fork-progress-events.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/agent_teams/F_100_swarmflow-verify-fork-progress-events.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 8991ac83ba78366650c48d1fbbf84dc7ee2913c4
  migration_sha256: 5459297b511eb6cc1e9a84aa1e5ae2bf6bf29206797ebcd55a2361265dbd1711
- migration_source: .agents/agent-docs/features/agent_teams/F_100_swarmflow-verify-fork-progress-events.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 8991ac83ba78366650c48d1fbbf84dc7ee2913c4
  migration_sha256: 5459297b511eb6cc1e9a84aa1e5ae2bf6bf29206797ebcd55a2361265dbd1711
migration_source: .agents/agent-docs/features/agent_teams/F_100_swarmflow-verify-fork-progress-events.md
migration_revision: 3870f17801870294c8ebd18e61d7e481906344d6
migration_blob: 8991ac83ba78366650c48d1fbbf84dc7ee2913c4
migration_sha256: 5459297b511eb6cc1e9a84aa1e5ae2bf6bf29206797ebcd55a2361265dbd1711
---

# Swarmflow verify/fork 结构化进度事件（VERIFY_STARTED/COMPLETED + fork 父标识）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-09-18 |
| 范围 | `workflow/engine/progress.py`（ProgressKind + 事件字段）、`workflow/engine/primitives.py`（verify() 事件发射、AgentSession fork 父标识）、`schema/events.py`（WorkflowProgressTeamEvent +7 字段）、`workflow/tool_swarmflow.py`（字段桥接）、测试 `test_verify_fork_progress_events.py`（新增） |
| 测试基线 | `tests/unit_tests/agent_teams/workflow/` 离线 UT（含新增 7 例） |
| Refs | #751（[SDD-0017](../designs/proposals/D_20260826_swarmflow-verify-primitive/design.md) verify / [SDD-0014](../designs/active/D_20260817_swarmflow-session-fork/design.md) fork 的可观测性补全） |

## 决策

1. **新增 `VERIFY_STARTED` / `VERIFY_COMPLETED` 两种事件**（`VERIFY_SETTLED` 为 `verify_settled` 旧事件名的 back-compat 别名，消费端路由到同一 handler），不新建事件通道：`WorkflowProgressEvent` 加 7 个 verify 专有字段（`verify_reviewers` / `verify_verdict` / `verify_threshold` / `verify_votes` / `verify_reviewer_labels` / `verify_reviewer_roles` / `verify_id`），加法兼容。STARTED 在 reviewer 扇出前发（名册 + 阈值），COMPLETED 在计票后发（verdict + 逐票明细）。journal 重放时事件按原序重发，下游按 label 幂等折叠。

2. **COMPLETED 的每票带 `name`，镜像 `_reviewer_call` 的 label 规则**（`reviewer.label or f"{base}-{i}"`），并携带 `agent_id` / `role`——消费端凭 name 与 reviewer 节点 label 对齐、凭 agent_id 与节点 id 对齐。decision 从引擎内部的 bool 映射回 `"pass"/"fail"`（None = 未投/畸形）。

3. **fork 父子关系用字段不用新事件**：fork() 时取父的 `self._label` 存入 `_parent_session_id`，fork 子会话每次 `send()` 的 `AGENT_STARTED` 携带 `parent_session_id`。父无 label 时为 None，前端不画边。

4. **团队事件桥接逐字段透传**：`WorkflowProgressTeamEvent` 加同名 7 字段，`tool_swarmflow._build_progress_message` 显式搬运（该桥是逐字段构造，漏改即字段被静默丢弃）。

## 拒绝的方案

- **verify 发独立 VOTE 事件（每票一条）**：票已在 reviewer 自己的 AGENT_COMPLETED.outcome 里，再发一条是重复通道；COMPLETED 聚合一次携带全部票，事件量 O(轮次) 而非 O(票数)。
- **`parent_session_id` 传 member_name**：不进快照的 agent 字段，前端无从解析；label 已满足跨层对齐。
- **COMPLETED 携带聚合 feedback 全文**：feedback 是逐票 feedback 的拼接（`_aggregate_feedback`），票里已有，不重复传输。

## 验证

- 离线 UT（`test_verify_fork_progress_events.py`，MockBackend）：STARTED/COMPLETED 各恰一次且有序；votes 的 name 与 reviewer 节点 label 对齐（含 `base-i` 回退）；SKIP reviewer → verdict=None + `voted=False`；fork 子会话 AGENT_STARTED 带 `parent_session_id` 而父/普通 session 恒为 None。
