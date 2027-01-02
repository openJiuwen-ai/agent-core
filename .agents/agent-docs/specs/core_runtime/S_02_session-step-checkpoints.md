---
title: S_02 单 Agent 按 Step 断点续跑
author: n993577028
author_email: nijialong1@huawei.com
id: S_02_session-step-checkpoints
type: S
modules:
- openjiuwen/core/session/checkpointer
- openjiuwen/core/session
- openjiuwen/core/single_agent/agents
- openjiuwen/harness/rails
files:
- openjiuwen/core/session/checkpointer/step_delta.py
- openjiuwen/core/session/checkpointer/step_storage.py
- openjiuwen/core/session/checkpointer/base.py
- openjiuwen/core/session/checkpointer/persistence.py
- openjiuwen/core/session/agent.py
- openjiuwen/core/single_agent/agents/react_agent.py
- openjiuwen/harness/rails/task_planning_rail.py
---

# S_02 单 Agent 按 Step 断点续跑

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/core/session/checkpointer/`、`openjiuwen/core/session/agent.py`、`openjiuwen/core/single_agent/agents/react_agent.py`、`openjiuwen/harness/rails/task_planning_rail.py` |
| 最近一次修订日期 | 2026-11-28 |
| 关联 feature | `F_20261124_1707_checkpoint-step-resume-develop.md` |

## 范围 / 边界

覆盖单 Agent Harness 在进程被杀或崩溃后，以同一 session 再拉起时按已落盘增量续跑的能力（core 侧）。
不覆盖 Team / 子 Agent / DeepResearch / SkillTurbo 的恢复策略，不新增对外 HTTP/前端/平台接口。
宿主的流式事件协议（例如 todo 列表的主动重发）不属于本契约。
同一 `(session_id, agent_id)` 只支持单写者；多进程并发续跑同一会话会写同名 seq 键并互相覆盖，框架不检测该冲突。
验证口径：单测覆盖内存 KV、SQLite 与 Redis（本地 fakeredis + CI 真 Redis）单写者；真实进程被杀/容器重启、外部 engine 的持久性、多写者并发未覆盖。

## 键与记录

- 记录键：`{session_id}:agent-step:{agent_id}:{seq:020d}`，一轮完整 ReAct 迭代一条，只追加不改写。
- 记录内容为 `StepRecord(seq, iteration, kind, query, context, state, state_full)`，`kind ∈ {step, final, interrupt}`。
- 不写 `agent_state_blobs`；step 落盘不调用 `AgentStorage.save`。
- 会话没有 agent id（无 card 且无 agent config）时，step 存储整体为 no-op。

## 开关

`ContextEngineConfig.enable_iteration_checkpoint`（默认 `True`）控制本能力。关闭时：

- `ReActAgent` 不取续跑点、不写任何 step 记录；循环行为与引入本特性前一致；
- `TaskPlanningRail` 不做 todo.json 快照；滚回只在存在待续跑点时动作，关闭状态下自然不触发；
- 全量 blob 的提交/恢复路径不变。
- 开关只约束“写”：此前打开时已写入、尚未清理的记录仍会在 `pre_agent_execute` 回放。若末条是普通 `step`（`resume_pending`），关闭状态的运行会在进入循环前把这条遗留 track 置为 `idle`（`settle_agent_steps`，不追加记录），随后 `post_agent_execute` 写全量 blob 并清理 step 键；因此关闭开关不会让这类 session 永久停写。跨进程、本轮未 `begin` 的进行中 commit 仍按 `resume_pending` 跳过，避免提前合并别人的未完成 request。
- `interrupt_agent_execute` 是关闭状态的唯一例外：HITL 中断仍追加一条 `interrupt` 记录，用于覆盖“中断已发生、blob 尚未落盘”的崩溃窗口；本轮 `post_agent_execute` 会写 blob 并清理。该路径不检查开关，因为它不产生可续跑的 step 进度，只保留中断当刻的状态。

默认开启，每完成一轮完整迭代产生一次 KV 写入；宿主可显式关闭以回到引入前的循环行为。内部方法（`Session`/`Checkpointer` 上的五个方法）在
两种状态下都存在，基类默认空操作。宿主按部署形态决定是否启用。

## 增量语义

- `append` / `reset` 复用 vcs `delta.py`；`replace_range` 只用于 step 路径，恢复时执行 `messages[start:end] = 新内容`。
- 选择规则：前缀增长且卸载表未变 → `append`；压缩/卸载导致中间段改写 → `replace_range`；对不齐或首条记录 → `reset`。
- 卸载全文留在工作区，增量只带截短消息与句柄；仅内存回退的 `offload_messages` 表随增量写入。
- 压缩召回标记 `[[COMPRESSION_RECALL: id=...]]` 原样保留，不剥除。
- 差分基线在进程内存中维护（上次成功写盘的编码快照）；写盘成功后才推进基线，失败则下一轮覆盖两轮。

## 生命周期

| 入口 | 行为 |
|---|---|
| `pre_agent_execute` | 先恢复 blob，再回放 step 增量，最后设置 `INTERACTIVE_INPUT` |
| `interrupt_agent_execute` | 追加 `interrupt` 记录，不写全量 blob |
| `post_agent_execute` | 有记录时按状态分流：`active`（本轮 `begin` 未 `end`）与 `resume_pending`（本轮未 `begin`，可能属于另一个进程）不写；`interrupted` 追加 `interrupt` 后写全量 blob，成功才清理 step 键；`idle` 写全量 blob，成功才清理。无记录时照旧写全量 blob。blob 已成功后 step 清理失败只告警，不回滚为任务失败 |
| `settle_agent_steps` | 开关关闭且本进程回放出待续跑记录时，把遗留 track 置为 `idle`（不追加记录），让下一次 `post_agent_execute` 走 blob+clear；基类默认空实现 |
| `release(session_id, agent_id)` | 精确前缀删除该 agent 的 step 键并丢弃进程内状态；仅给 session_id 时按精确前缀删除整个会话并丢弃该会话的进程内状态 |
| `Session.save_agent_step / begin_agent_steps / peek_agent_step_resume / end_agent_steps / settle_agent_steps` | 转发到当前 checkpointer；若该 checkpointer 暴露 `delegate`（宿主包装层），沿一层 `delegate` 转发到真实 checkpointer，兼容未实现 step 转发的包装层；基类默认空实现 |

- 状态由 run 边界驱动：`begin` 标记 `active` 并取走续跑点，`end` 按 `interrupted` 标记 `interrupted`/`idle`；`end` 在 `finally` 中断言状态，不掩盖原始异常。
- HITL 中断的 abort 收尾按 `interrupted` 关闭 track，不追加 `final`，保证崩溃窗口内最后一条仍是 `interrupt`；abort 已提交并清理记录后，`invoke` 的 `finally` 不再二次关闭。
- 校验失败（未进入循环）的 invoke 不关闭 step 记录，保留续跑点。

## 恢复语义

- 从空状态按 seq 依次 `apply`；遇到第一条反序列化失败的记录即截尾删除该条及其后全部键。
- 最后一条为 `step`：状态 `resume_pending`，续跑点 `StepResume(last.iteration, last.query)`，从 `iteration + 1` 起跑；为 `interrupt`：走原 HITL 恢复路径；为 `final`：空闲，不续跑。
- 再拉起时 query 与续跑点一致则不重复写入用户问题，不一致则作为新消息写入；`max_iterations` 预算不重置。
- 续跑点已经用尽预算时（崩溃发生在最后一轮完成后），不新增迭代，直接按 `on_max_iterations` 策略收尾；这是预算不重置的既定结果。
- `AgentStepStorage` 的进程内基线优先：同一进程的临时 session 恢复时直接回填基线，不读盘。

## 耐久性

- provider 自建与宿主传入的 SQLite 引擎均在每条连接执行 `PRAGMA synchronous=FULL`。
- MySQL / PostgreSQL 只检测 `innodb_flush_log_at_trx_commit` / `synchronous_commit` 并告警，不修改服务端全局参数；PostgreSQL 仅 `on` / `local` 视为具备本地持久性，`remote_write` / `remote_apply` / `off` 均告警。
- Redis：step 记录写入 `RedisStore`（`RedisCheckpointer`，develop 起）。`SET` 返回成功只表示已写入主节点内存，落盘/副本持久性由部署侧 AOF `appendfsync` / RDB 策略保证，框架不额外保证。step 键不设 TTL，靠 request 结束 `clear` 与 `release` 前缀删除兜底；「blob 过期 + step 残留」为已知边界（未实现 TTL 对齐）。
- 写盘在进入下一轮之前同步完成；写盘失败不中断任务，基线不前进。

## 性能约束

- 每轮 append 读取 session 自身状态（`get_state(copied=False)`），不拷贝上下文；只对很小的 state 轨做 detached 拷贝。
- 读取与编码在第一个 `await` 之前同步完成，期间不得被其他任务修改；编码结果与 state 拷贝构成基线，不保留活对象引用。
- 每个 context 每轮只编码一遍，并与内存基线做 diff；不在热路径上调用会做全量深拷贝的 `build_step_snapshot()`。
- state 含点号键或非 str 键时无法用 vcs 路径表达，记录回退为整份 state；同一 track 首次回退会打一次告警，便于定位增量收益归零。

## 不变量

| # | 不变量 |
|---|---|
| N1 | 只有完整的 step 才成为可恢复记录；前半轮不落盘，重跑整轮 |
| N2 | 已落盘的 step 键只追加、不改写 |
| N3 | 未落盘一轮整轮重跑；框架不判断工具是否已产生副作用 |
| N4 | 同一 session 才能续上；框架不提供按任务 id 找回 session 的接口 |
| N5 | 任务结束前不得清理 step 增量；结束时先写全量 blob，成功后清理 |
| N6 | 记录写入返回成功时数据已落盘（fsync 语义） |
| N7 | 同一 `(session_id, agent_id)` 假定单写者；seq 由进程内计数器分配，多写者并发冲突不检测 |
