# 自主模式：cold recover 回放待审 IN_REVIEW

## 元信息

| 项 | 值 |
|---|---|
| 类型 | feature |
| 关联模块 | openjiuwen/agent_teams/agent/coordination/handlers |
| 日期 | 2026-12-11 |
| 关联 bug | 专家团 stop/continue 后 reviewer 卡在 `IN_REVIEW`（`TASK_SUBMITTED_FOR_REVIEW` 丢失） |
| 关联 spec | S_03_coordination-protocol.md |

## 背景

自主模式下，作者 `complete_task` 后任务进入 `IN_REVIEW`，并向 reviewer 广播瞬时事件
`TASK_SUBMITTED_FOR_REVIEW`。`TaskBoardHandler.on_task_submitted_for_review` 据此投递
`task-review-request`。该事件**不落邮箱、不持久化**。

成员 `stop` → `cold_recover` / remount 后：

1. 事件不会重放；
2. F_69 的 `on_initial_task_poll` → `_nudge_idle_agent` 只渲染 claimable pending 与
   `assignee == self`，**不覆盖「我是别人任务的 reviewer」**；
3. 周期 `POLL_TASK` / stale-claim 也排除 `IN_REVIEW`（author 等裁决是正常 idle）。

结果：板上有待审任务，reviewer 却永久静默，直到人类催审或外层超时。

## 行为变更

1. **`on_initial_task_poll`（自主）** 在原有 assignee 板巡视之后，调用
   `_replay_pending_reviews`：`TeamTaskManager.get_review_tasks(self)` 取出待审任务，
   经 `_deliver_review_request` 投与 live submit 同构的 `task-review-request`。
2. **共用投递 + 去重**：live `on_task_submitted_for_review` 与 replay 共用
   `_deliver_review_request`；按 `(task_id, review_round)` 记入
   `_delivered_review_keys`，避免同一 run cycle 内双投。  
   **`on_initial_task_poll` 入口清空该集合**（对齐 `team_completion.rearm()` 的
   start/resume/recover 边界），避免「live 已投 → stop/continue → 同 handler 再
   入队 INITIAL_POLL」时把冷恢复回放误吞。live 路径读 `review_round` 为
   best-effort（`get` 失败回退 0，不阻断唤醒）。
3. **调度模式不变**：`ScheduledTaskBoardHandler.on_initial_task_poll` 仍为 no-op；
   待审 handoff 继续走调度器邮箱路径。

无新增表字段；不把 review replay 挂到周期 `POLL_TASK`（避免无事件时每 30s 重扫）。

## 决策

| 选项 | 结论 | why / why-not |
|---|---|---|
| 扩 `_nudge_idle_agent` 板片含 reviewer | 否 | 板巡视语义是「可接的活」；review 是定向 verify steer，文案与 claimable 列表不同 |
| 只在 poll 里查 `IN_REVIEW` 另投 | 是（本方案） | 与 F_69 对称：首启补瞬时事件缺口；复用 `get_review_tasks` |
| 周期 poll 也扫 | 否 | 与 F_69「不挂 POLL_TASK」一致，防止空转烧轮 |
| 跨进程持久去重 | 否 | kernel 级集合足够；新 kernel 本就该再看板上是否仍 `IN_REVIEW` |

## 验证

- `pytest tests/unit_tests/agent_teams/agent/test_mode_handlers.py` → **15 passed**（含既有 F_62/F_69 与下列新增）
  - `test_startup_survey_replays_in_review_for_reviewer`
  - `test_startup_review_replay_is_idempotent_within_kernel`
  - `test_startup_survey_does_not_replay_review_to_author`
  - `test_scheduled_startup_skips_in_review_replay`
  - `test_live_submit_and_startup_replay_share_dedup`

## 遗留

- Leader 不作 `enqueue_initial_task_poll`（既有约定）；若 leader 本人是 reviewer，仍依赖
  live 事件或人类输入唤醒，不在本次范围。
