---
id: F_20261124_1707_checkpoint-step-resume-develop
title: 单 Agent 按 Step 断点续跑移植到 develop
type: F
author: n993577028
author_email: nijialong1@huawei.com
date: 2026-11-24
designs: []
design_note: core 侧正式落地的方案先在 dev-stable 实现并评审（agent-core #3885 / #3889 / #3923，需求 jiuwenswarm#6553），develop 只做移植与适配，无独立 D 文档；设计背景见 jiuwenswarm issue 6553 与 dev-stable PR 描述。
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
- tests/unit_tests/core/session/checkpointer/test_step_delta.py
- tests/unit_tests/core/session/checkpointer/test_step_storage.py
- tests/unit_tests/core/session/checkpointer/test_persistence_step_checkpoint.py
- tests/unit_tests/core/session/checkpointer/test_step_resume_e2e.py
- tests/unit_tests/core/single_agent/agents/test_react_agent_step_resume.py
- tests/unit_tests/harness/rails/test_task_planning_step_todo.py
path_date: '2026-11-24'
path_topic: checkpoint-step-resume-develop
path_date_note: 原稿 .agents/agent-docs/features/F_20261124_1707_checkpoint-step-resume-develop.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '17:07'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261124_1707_checkpoint-step-resume-develop.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: e295a35ac90f5897c448963510966ff7c34e6020
  migration_sha256: 5aa9bd1a5f32589c7edea0eb782af35d4249b01eb274b437f5d610dc7ab44b31
- migration_source: .agents/agent-docs/features/F_20261124_1707_checkpoint-step-resume-develop.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: e295a35ac90f5897c448963510966ff7c34e6020
  migration_sha256: 5aa9bd1a5f32589c7edea0eb782af35d4249b01eb274b437f5d610dc7ab44b31
- migration_source: .agents/agent-docs/features/F_20261124_1707_checkpoint-step-resume-develop.md
  migration_revision: 487ba93977ef912a238b2eb166dc93c762e8f809
  migration_blob: e295a35ac90f5897c448963510966ff7c34e6020
  migration_sha256: 5aa9bd1a5f32589c7edea0eb782af35d4249b01eb274b437f5d610dc7ab44b31
migration_source: .agents/agent-docs/features/F_20261124_1707_checkpoint-step-resume-develop.md
migration_revision: 719e49cdb05c2bfa988c4ddcae158da2125cd54d
migration_blob: 77afc46bda8f7a89dd42f72c6f26dcb81d22b9a0
migration_sha256: d7fc74f27925e580f9dd949dc7650cb9de8ff83a3732de49cf0199fc37dcf92f
---

# 单 Agent 按 Step 断点续跑移植到 develop 实施记录

## 关联依据

- 设计：dev-stable 实现与其评审记录——agent-core `#3885`（增量落盘与恢复）、`#3889`（无 card session 修复）、`#3923`（每轮落盘 CPU 优化），需求单 jiuwenswarm#6553。
- spec：`S_02_session-step-checkpoints`（新建）。
- 日期：2026-11-24。
- 实际实施范围：core 侧完整能力（增量落盘、崩溃续跑、todo.json 快照与滚回、落盘耐久性、性能优化）。宿主侧事件（续跑首帧主动重发 todo.updated）不在本仓范围，develop 的宿主当前也无对应代码。

## 决策归属与关系

dev-stable 与 develop 长期分叉，本记录是同一特性在 develop 的落地归档，不替代 dev-stable 的 PR 记录；两者代码以各自分支为准。本仓此前没有 session/checkpointer 的 spec，本次新建 `S_02` 承载契约。

## 上下文与跨边界影响

- 产生方：`ReActAgent` 在每轮完整迭代后调用 `Session.save_agent_step`；`TaskPlanningRail` 在 `after_react_iteration` 写 todo.json 快照，在 `before_invoke` 检测待续跑点时滚回文件。
- 载体：`PersistenceCheckpointer` 的 KV 键；进程内 `AgentStepStorage._tracks` 保存差分基线。
- 恢复：`Session.pre_run → pre_agent_execute → blob → step 回放 → 交互输入`。
- 失败与终态：写盘失败不中断任务且基线不前进；`finally` 关闭 step 记录；任务结束时写全量 blob 成功后清理增量。

## 实际实现与开发决策

1. **框架部分按 dev-stable 的最终实现移植**：`step_delta.py`、`step_storage.py` 原样引入；`base.py` / `persistence.py` / `agent.py` 以 cherry-pick 自动合入为准。
2. **`ReActAgent` 按 develop 的钩子点手工落地**：develop 的 `_inner_invoke` 与 dev-stable 分叉较大，未整文件套用，而是在 `interruption_state` 之后取续跑点、在 `elif not resume_continuation` 之前插入续跑分支、在 `AFTER_REACT_ITERATION` 之后写增量、两条无 tool_calls 结束路径各写 `final`、`finally` 先关 step 再提交；abort 路径通过 `_handle_context_abort` 新增 `close_steps` 参数，在 commit 前关闭记录。
3. **todo 快照适配 develop 的文件设施**：develop 没有 `todo_store`、`ToolSnapshot`/`missing_ok` 选项，改为"普通读 + 父目录列表探测"区分空文件与缺失文件；滚回用 `write_file(prepend_newline=False)`。
4. **不引入代际重打**：develop 的 `TodoItem` 没有 `generation_token` 字段，也没有宿主侧代际过滤，因此不移植 dev-stable #10746 的续跑保代际逻辑；待 develop 侧未来引入代际体系时再评估。
5. **按 issue 建议补开关 `ContextEngineConfig.enable_iteration_checkpoint`（默认开启）**：关闭时 ReActAgent 不取续跑点、不写 step 记录，TaskPlanningRail 也不做 todo 快照，基线行为与引入前一致。两个有意例外：HITL 的 `interrupt_agent_execute` 仍追加一条 interrupt 记录，用于保留“中断已发生、blob 尚未落盘”的崩溃窗口；若关闭前已有 `resume_pending` 遗留记录，run 通过参数校验、进入循环前会把它 `settle` 为 idle（不追加记录），由 `post_agent_execute` 写 blob 并清理，避免该类 session 永久停写。跨进程 mid-task commit 仍按 `resume_pending` 跳过。默认开启与 dev-stable 的默认生效保持一致；宿主可按需显式关闭。
6. **任务结束清理顺序**：先写全量 blob、成功后才删 step 键；序列化失败时保留增量，避免数据丢失。
7. **检视回合补充（2026-11-28，CR-1/CR-2）**：新增 `settle_agent_steps`（`AgentStepStorage` → `PersistenceCheckpointer` → `Session`），只把回放出的 `resume_pending` track 置为 idle，不写盘；`ReActAgent` 在开关关闭、存在遗留续跑点且已通过参数校验后调用它。HITL interrupt 路径保持不受开关约束，按 CR-2 的文档方案显式记录该例外，不改 `interrupt_agent_execute` 的写盘方式。
8. **检视回合补充（2026-12-01 检视意见，2026-12-02 处理）**：HITL 中断的 abort 收尾透传 `interrupted`，不再落 `final`；abort 已提交并清理后 `invoke` 的 `finally` 跳过二次收尾。宿主传入的 SQLite `db_client` 也挂 `PRAGMA synchronous=FULL`。blob 写成功后 step 清理失败只告警，不让已完成任务报错。总索引按 `sync_documents.py` 重新生成，移除手工插入的重复段。
9. **总结检视补充（2026-12-02）**：PostgreSQL `synchronous_commit` 仅 `on` / `local` 视为本地持久，`remote_write` / `remote_apply` 也告警。`state_full` 回退在同一 track 首次触发时告警。快照编码抽为不拷贝的 `encode_step_snapshot`，`append` 与 `build_step_snapshot` 共用。S_02 明确同一 `(session_id, agent_id)` 单写者、预算用尽后的续跑行为，以及单测未覆盖真实重启/外部 engine/多写者。
10. **宿主联调补充（2026-12-07）**：jiuwenswarm develop 新增的 `ContextCheckpointer` 包装层未转发五个 step 方法，导致 core 的 step 调用落到 `Checkpointer` 基类空实现，宿主验证时 SQLite 没有 `agent-step` 键。core 侧在 `Session._step_checkpointer()` 中沿一层 `delegate` 找到真实 checkpointer，五个 step 方法统一走该 helper；宿主无需改动即可恢复落盘。新增包装层转发单测；宿主原样回归验证：崩溃前出现 step 键，同 session 再拉起从下一轮继续，请求结束后 step 键清空。包装层正式的 delegation 仍建议由 jiuwenswarm 后续补齐，避免以后新增 Checkpointer 方法再次被吞。
11. **Redis 后端支持（2026-12-22）**：`RedisCheckpointer` 挂接 `AgentStepStorage(self._redis_store, serializer="pickle")`，实现 `save_agent_step / begin_agent_steps / peek_agent_step_resume / end_agent_steps / settle_agent_steps / forget_agent_steps` 六个方法（薄委托，与 `PersistenceCheckpointer` 一致）；`pre_agent_execute` 在 blob 恢复后补 `_step_storage.recover`，`interrupt_agent_execute` 从写全量 blob 改为 `end(interrupted=True)`，`post_agent_execute` 按 `has_records/status` 分流（active/resume_pending → flush_state；interrupted/idle → 写 blob 后 clear step），`release` 的 per-agent 分支补 step clear（不 forget，与 `PersistenceCheckpointer` 一致）、整 session 分支 `delete_by_prefix` 后 `forget_session`。与 persistence 的差异：Redis `_agent_storage.save` 返回 `None` 且失败时 raise（故不依赖返回 bool 判成功）；step 键不设 TTL（长任务进行中不随 blob 的 `default_ttl` 过期），靠 request 结束 clear 与 release 前缀删除兜底，「blob 过期 + step 残留」为已知边界。本地无 Redis，用 `fakeredis` 起 `RedisStore` 验证；真 Redis 行为待 CI。

## 与设计的偏差

- dev-stable 设计中的"续跑轮不递增 todo 代际并补发 todo.updated"属于宿主行为；develop 无对应实现，故本仓不落地，影响是续跑首帧的 todo 展示由宿主的既有刷新路径决定。
- todo 快照的读取由"snapshot 选项"改为"普通读 + 目录探测"，语义等价，后端不可判定时按未知处理并跳过快照。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-11-24 定向新测试 | develop 分支工作区，Windows 11 / Python 3.11 | `uv run pytest tests/unit_tests/core/session/checkpointer tests/unit_tests/core/single_agent/agents/test_react_agent_step_resume.py tests/unit_tests/harness/rails/test_task_planning_step_todo.py` | 91 passed | 无 |
| 2026-11-24 受影响目录 | 同上 | `uv run pytest tests/unit_tests/core/session tests/unit_tests/core/single_agent tests/unit_tests/harness/rails` | 2014 passed，2 failed | 2 条失败均为环境问题且未被本分支改动：`test_colliding_and_path_like_ids_survive_flush_load`（Windows 非 ASCII 路径读取）、`test_snapshot_cyclic_symlink_is_empty`（Windows 符号链接权限） |
| 2026-11-28 检视修改（CR-1/CR-2） | develop 分支工作区，Windows 11 / Python 3.11 | `pytest tests/unit_tests/core/session/checkpointer`、`pytest tests/unit_tests/core/session`、`pytest tests/unit_tests/core/single_agent`，以及 step-resume 定向批次 | 72 / 509 / 250 passed；定向批次 119 passed | 未跑全仓 UT |
| 2026-12-02 检视修改与索引重生成 | 合并 `upstream/develop` 后的工作区，Windows 11 / Python 3.11 | `pytest tests/unit_tests/core/session/checkpointer/test_persistence_step_checkpoint.py tests/unit_tests/core/single_agent/agents/test_react_agent_step_resume.py tests/unit_tests/agent/react_agent/test_react_agent_cancel_context.py` | 59 passed | 另跑 checkpointer 目录时上游新增的导入隔离用例在本机因 Windows 子进程缺 `SystemRoot` 失败，非本分支代码问题 |
| 2026-12-02 总结检视补充 | 同上 | `pytest tests/unit_tests/core/session/checkpointer tests/unit_tests/core/single_agent/agents/test_react_agent_step_resume.py tests/unit_tests/agent/react_agent/test_react_agent_cancel_context.py` | 110 passed，2 failed | 2 条失败仍为上游导入隔离子进程缺 `SystemRoot` 的 Windows 环境问题 |
| 2026-12-07 宿主包装层兼容修复 | `upstream/develop` 工作区，Windows 11 / Python 3.11；jiuwenswarm develop 验证 worktree | `pytest tests/unit_tests/core/session/checkpointer/test_session_checkpointer_injection.py`、`pytest tests/unit_tests/core/session tests/unit_tests/core/single_agent`；jiuwenswarm 服务 + SQLite 崩溃续跑 | 定向 52 passed；core 回归 809 passed，3 failed（已知 Windows 环境问题）；宿主原样：崩溃前出现 `agent-step` 键，同 session 再拉起从下一轮继续，结束后 step 键清空 | 未做真实 OS kill -9/容器重启；宿主 `ContextCheckpointer` 的正式 delegation 仍建议后续补齐 |
| 2026-12-22 Redis 后端 step 续跑 | `feat/redis-checkpointer-step-resume` 工作区，Windows 11 / Python 3.11，fakeredis | `pytest tests/unit_tests/core/session/checkpointer/test_redis_step_checkpoint.py` | 6 passed（save 写 step 键且无 TTL、六方法委托、pre 恢复续跑点、post 合并 blob 清 step、interrupt 只写 step 不写 blob、release 清 step） | 本地无真 Redis，未跑 `tests/unit_tests/extensions/checkpointer`（CI 有真 Redis）；cluster/AOF 持久性未覆盖 |

### 可见行为、副作用与证据有效范围

- 模型可见：续跑后上下文、工具结果与迭代序号连续；`max_iterations` 预算从上次完成轮继续计算。
- 文件副作用：续跑前 `todo.json` 被滚回到上一道完成 step 的快照；文件快照记录的迭代仍会随 step 增量恢复。
- 证据对应本分支当前工作区与上述版本；dev-stable 的实现差异（todo_store、generation token）不适用于本分支结论。

## 验证结论

- 已证明范围：单 Agent 崩溃续跑、增量格式、损坏截断、无 card 会话 no-op、todo 快照与滚回、abort 顺序。
- 未覆盖或未通过的承诺：真实进程被杀后的跨进程续跑只在 SQLite 单测中模拟（`test_step_resume_e2e`），未做真实平台重启联调；多写者并发写同一 `(session_id, agent_id)`、外部 engine 的持久性未覆盖；单测基于内存 KV、SQLite 与 fakeredis 单写者（真 Redis 待 CI）。宿主侧续跑首帧的 todo 刷新不在本仓范围。
- 可支持的交付判断：满足 core 侧验收范围，可进入检视；宿主联动需另行确认。
