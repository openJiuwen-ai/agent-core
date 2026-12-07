---
id: B_20261203_2009_shutdown-member-blocks-respawn
title: SHUTDOWN 成员行保留阻塞同名重新 spawn
type: B
author: DaiYuxin511
author_email: 455472400@qq.com
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/tools/database/member_dao.py
- openjiuwen/agent_teams/tools/team.py
- tests/unit_tests/agent_teams/test_team.py
- tests/unit_tests/agent_teams/test_hitt.py
designs: []
design_note: 功能缺失修复，无独立设计文档；行为依据 B_10（SHUTDOWN 不可复活）与 S_05 / S_08（spawn_member 契约）。与 B_10 的"禁复活"正交：B_10 禁的是不删行改状态复活，本次是删行后重新 spawn 全新成员。
---

# SHUTDOWN 成员行保留阻塞同名重新 spawn 修复记录

## 现象与影响

用户报告（issue #2504）：企业版 0.0.13g 集群模式下，通过会话删除人类成员后，再以同名重新添加时 leader 回话："成员名仍然存在（处于已关闭状态），无法重复创建。我换一个成员名重新添加你。"

事实链：

- `shutdown_member` 是两阶段流程，终态落 `SHUTDOWN`（`retire_target` 决定，`force=True` 一律 `SHUTDOWN`）；`SHUTDOWN` 是永久退场终态，DB 行保留不删（`B_10` / `S_04` / `S_05` / `S_08` 多处 spec 强调）。
- `spawn_member`（`team.py:977-986`）入口只判 `get_member` 是否存在，**不区分 status**——`SHUTDOWN` 状态的成员也算"已存在"，直接返回 `MemberOpResult.fail("Member <name> already exists in team <team>")`。
- 原 `delete_unstarted_member`（`member_dao.py:419`）严格只删 `UNSTARTED` 状态，docstring 自称"唯一删成员路径"，无法清理已退场状态行。
- leader LLM 看到 "already exists" 后给用户回自然语言，建议"换一个名字"——但用户期望的是同名重建。

## 关联设计与当前契约

- `B_10` 明确拒绝"复活"——让 `auto_start_member` / `recover_member` / `spawn_member` 在**不删行**的前提下把 `SHUTDOWN` 状态改回 `UNSTARTED`。理由是"为一次改派打开复活口子会让 `shutdown_member` 失去意义"。
- `B_10` 同时写"要复用成员，**新建一个名字**"——这是一条**设计倾向**（换名字而非真删/同名重用），不是 B_10 拒绝"复活"的核心论点，属软约束。
- 本次修复与 B_10 的"禁复活"**正交**：本次是"真删 + 重建"（删行后全新 spawn），不是"复活"（不删行改状态）。B_10 的核心论点依然成立。

## 根因与修复决策

根因：agent-core **功能缺失**——没有"真删任意状态成员"的公开接口。`SHUTDOWN` 成员行保留是设计意图（历史记录），但 `spawn_member` 入口未对 `SHUTDOWN` 状态做"先删再建"的处理，导致同名重建路径被堵。

修复（`spawn_member` 入口对已退场状态先删行再新建）：

1. `member_dao.py` 新增 `delete_member_row(member_name, team_name)`（`member_dao.py:439-466`）：删终态 `SHUTDOWN` 行（`WHERE status = SHUTDOWN` 守卫；`SHUTDOWN_REQUESTED` 不在守卫内——该状态成员的 runtime 可能仍活、其 `finalize_member` 会把同名新行翻成 `READY` 使重建搁浅），返回 `rowcount == 1`。状态守卫在 SQL `WHERE` 子句里，调用方漏判状态时行不会被删。与 `delete_unstarted_member`（`UNSTARTED` 守卫）并列，docstring 说明用途与调用方。
2. `team.py` 提取 `_cleanup_member_after_deletion(member_name)` 私有方法（`team.py:3099-3120`，workspace/cache 清理）：原 `delete_unstarted_member` 的清理逻辑抽出，`delete_unstarted_member`（UNSTARTED 回滚）和新增的 `delete_member`（已退场状态删行）共用。
3. `team.py` 新增 `delete_member(member_name)` backend 方法（`team.py:3043-3097`）：先调 DAO `delete_member_row`（`SHUTDOWN` 守卫）删行，删行成功后再重置该成员名下非终态任务（`PLANNING` / `IN_PROGRESS` / `IN_REVIEW` → `PENDING` + 清 assignee），避免删行 + 同名重建后新成员静默继承旧化身的在途任务；最后调 `_cleanup_member_after_deletion`。删行在前、重置任务在后的顺序保证：只有真正持有删行的调用方才动任务（并发同名重建时对手已删行则 `delete_member_row` 返回 `False`，不碰任务）。
4. `team.py` 改 `spawn_member` 入口（`team.py:977-1100`）：判据收窄为终态 `SHUTDOWN`（`SHUTDOWN_REQUESTED` 不在重建判据内——其 runtime 可能仍活，同名重建会让 `finalize_member` 把新行翻 `READY` 使重建搁浅）。`delete_member` 调用放在所有参数校验（isolation / worktree / team_exists）通过后、`prepare_member_workspace` **之前**——先清旧工作区/cache 再建新的，避免 cleanup 拆掉刚 prepare 好的新工作区（PR #4156 检视）。检查 `delete_member` 返回值（并发同名重建时对手已删行则显式报错重试）。`create_member` 失败时报"旧行已删、新行未建"的显式错误。其他状态（`READY` / `BUSY` / `UNSTARTED` / `SHUTDOWN_REQUESTED` 等）仍按原逻辑拒绝。

拒绝的备选：

- **让 `shutdown_member(force=True)` 走真删除**：force 路径同时承担"立即 teardown runtime"和"真删 DB 行"两件事，语义变重；且需全量梳理 force 调用方影响面。本次保持 `shutdown_member` 语义不变，把"真删"收敛在 `spawn_member` 入口。
- **让 `spawn_member` 对 `SHUTDOWN` 状态成员允许"重置复活"**：直接违反 B_10 的核心决策（禁复活），需更大幅度的设计变更，影响冷恢复路径、任务锁阈值、收件人阈值等多处 spec。
- **cascade 清理 task/message 悬空引用**（已调整为部分实现）：`SHUTDOWN` 成员已退场，task.assignee / message.to_member_name / from_member_name 是普通字符串列（无 FK 约束）。原方案完全不清理，但同名重建后新成员会静默继承旧化身的非终态任务（IN_PROGRESS / PLANNING / IN_REVIEW）——既不上报为滞留任务，又因"每成员至多一个活跃任务"约束挡住新成员认领新任务。本次在 `delete_member` 删行前重置这些任务回 `PENDING` + 清 assignee；终态任务（COMPLETED / CANCELLED）的 assignee 保留为历史记录，PENDING+assignee 任务（scheduled 模式的"已分配未开工"）保留不动（新成员可正常开工）。message 的 `to_member_name` / `from_member_name` 仍不清理——靠查询层 `member_exists` / status 过滤容错，与 `SHUTDOWN` 行保留时行为一致。

## 回归证据与适用范围

- 新增 4 个用例：
  - `test_spawn_member_replaces_shutdown_member`（`test_team.py`）：普通 teammate `SHUTDOWN` 后重新 spawn 同名成功。
  - `test_spawn_member_rejects_live_member`（`test_team.py`）：非 `SHUTDOWN`（`READY`）状态仍拒绝（防回归）。
  - `test_delete_member_removes_any_status_row`（`test_team.py`）：`delete_member` 删任意状态行。
  - `test_respawn_human_agent_after_shutdown`（`test_hitt.py`）：**贴近 issue 场景**——`spawn_human_agent("student-1")` → `SHUTDOWN` → 再 `spawn_human_agent("student-1")` 同名成功。
- 全量回归：`pytest tests/unit_tests/agent_teams/test_team.py tests/unit_tests/agent_teams/test_hitt.py tests/unit_tests/agent_teams/runtime/test_dispatch_payload.py` → **210 passed**。
- 既有断言核对无冲突：`test_delete_unstarted_member_only_removes_untouched_rows`（UNSTARTED 守卫不变）、`test_shutdown_member_event_carries_retire_target`（shutdown 事件语义不变）均通过。
- 未验证：真实集群环境端到端——单测覆盖核心路径，真实环境需提 PR 后在集群验证。

## 防错模式与资料同步

- 提炼模式：**`SHUTDOWN` 是永久退场终态（行保留），但同名重建是合法操作**（删行 + 全新 spawn，非复活）。`spawn_member` 入口对 `SHUTDOWN` 状态做"先删再建"处理。
- 本次同步：`S_08` 不变量 19 补充 `delete_member` 路径说明；`S_05` 第 70-73 行 `spawn_member` 契约补充"`SHUTDOWN` 状态先删行再新建"。
- `B_10` 无需修订：本次修复与 B_10 的"禁复活"正交，B_10 的核心论点（`SHUTDOWN` 不可改状态复活）依然成立。

## 遗留与后续

- message 的 `to_member_name` / `from_member_name` 悬空引用未主动清理：靠查询层 `member_exists` / status 过滤容错，与 `SHUTDOWN` 行保留时行为一致。如需更干净的 cascade 清理，后续可在 `delete_member` 中补充 message 释放逻辑。
- jiuwenswarm 仓配套修复：`_db_member_roles`（`enterprise/team/membership.py`）过滤 `SHUTDOWN` 成员，修复 `_spawn_seat` 短路逻辑导致 web 端 HITT 加入路径绕过 agent-core 改动的问题（见 jiuwenswarm 仓 commit）。
- 排查发现 `task_dao.py:1706` `delete_task` 无状态守卫（当前仓库内无调用方），属潜在风险，后续按需补充终态守卫。
- 其余无遗留。
