# Agent Teams Agent

`TeamAgent` 运行时主骨架。`TeamAgent` 是单一实现——同一个类同时承担 leader 和 teammate 两个角色，通过 `TeamRole` 切换行为，内部组合一个 `DeepAgent` 跑 LLM。本目录把 TeamAgent 的内部结构按"四象限"+ 协作层组织。

## 四象限分解

`TeamAgent` 的字段被刻意分到四个文件，避免一个类塞 100+ 字段：

| 象限 | 文件 | 含义 |
|---|---|---|
| **静态数据** | `blueprint.py` | `TeamAgentBlueprint`，frozen dataclass。构造时确定的配置，整个生命周期不变（spec、role、member_name、desc、prompt 等） |
| **运行时可变状态** | `state.py` | `TeamAgentState`。**只放跨 operator 的字段**——operator 内部状态（spawn_manager 的 spawned_handles、coordination 的 subscribed_topics 等）留在 operator 自己里。典型跨 operator 例：`team_cleaned`（tool/clean 路径写、stream round-end 读）、`idle_since`（stream operator 写、coordination 的 stale sweep 读，见 [[F_65_runtime-idle-clock-stall-nudge]]）、`member_registry`（leader-only：coordination 的 member handler 写他人、`_update_status` 写自己、stream operator 读并发 marker，见 [[F_74_leader-member-activity-and-team-idle]]） |
| **每实例资源** | `resources.py` | `PrivateAgentResources`。这个 TeamAgent 独占的资源（DeepAgent、worktree manager、memory manager、非 leader 进程内成员的任务告知 tracker `task_event_tracker` 等）。每个 member 一份 |
| **每进程基础设施** | `infra.py` | `TeamInfra`。**进程内**所有 member 共享的资源（messager、db、team_backend 等）。leader 和 teammate 在不同进程，所以 "共享" 是 per-process 而不是跨实例单例。也持有 tiny-agent 资源：`tiny_agent_model_resolver`（model_name→TeamModelConfig）+ `tiny_agents`（team-scoped tiny agent 按名缓存，`stop`/`shutdown` 时 dispose）。见 `tiny_agent.py` / F_45 |

新增字段前先想：跨 operator 吗？跨实例吗？跨进程吗？放错象限就会出现"这个状态我看到 3 处都在改"的代码烂味。

## Manager / 协作层

| 文件 | 类 | 职责 |
|---|---|---|
| `team_agent.py` | `TeamAgent(BaseAgent)` | 唯一对外类。leader / teammate 都是它，行为由 `blueprint.role` 切。`auto_start_member` / `auto_start_all` 用于 interact dispatch 层 best-effort lazy startup |
| `agent_configurator.py` | `AgentConfigurator` | DeepAgent 装配：team rail 经 `RailSpec` 声明式注入 `build_spec.rails` + live handle 注入 `BuildContext.extras`（不再手动 `new` rail / 不再有 customizer，见 `.agents/agent-docs/feature-impl/F_20260604_declarative-harness-assembly.md`）；`_resolve_team_mode` 在这里 |
| `member.py` | `TeamMember` | 成员状态机封装 |
| `member_factory.py` | `create_member_handle(...)` | 集中 TeamMember 构造，leader / teammate 路径共用一份实现 |
| `member_activity.py` | `MemberActivityRegistry` + `IdleSignal` + `parse_member_status` | **leader-only** 的全成员状态内存视图（含自己）。唯一问题是"团队里还有没有东西在动"：`record()` 写状态并返回 `IdleSignal`（有人在动→`CANCEL`，全员静止的上升沿→`SCHEDULE`，其余 `NONE`；初始不武装——刚建好的团队天然静止，报 idle 是噪音），`seed()` 用 DB 名册整体替换（团队不存在 / 成员为空不报错）。静止集是 `MEMBER_QUIESCENT_STATUSES`，**不是**完成判定的 `MEMBER_SETTLED_STATUSES`。**本文件不含任何计时概念**——2s 去抖窗口与那个 task 归 `StreamController`；**也不含任务板概念**——idle 的第二条件（任务板无非终态任务）由 `StreamController` 在去抖之后另问，registry 只回答成员那半个问题。见 [[F_74_leader-member-activity-and-team-idle]] / [[F_77_team-idle-requires-a-settled-task-board]] |
| `goal_coordinator.py` | `TeamGoalCoordinator` | Goal 模式在 team 侧的全部接线，开了 goal 的成员各持一个（`TeamAgent._setup_goal`）。harness 负责驱动 goal，它只回答"什么时候"。**成员**：`_sync_task_goal` 作为 harness 的 `goal_ready` 在每轮收尾时对账——名下 in_progress 的任务没有 goal 就立、goal 对应的任务已不归我就清；调度器开工、计划批准、评审打回、改派、取消因此由这一处覆盖，**没有按事件各挂一个 hook**。goal 被评估为完成而任务没提交时只提醒一次去提交，不重开 goal。**Leader**：`open_user_goal` 以用户输入立项；`_leader_ready` 等其它成员全部静止；`holds_completion` 在 goal 仍 ACTIVE 时拦住 `TEAM_COMPLETED` 并顺手 nudge；`on_team_quiet` 接 `team.idle` 去抖到点。goal 转 BLOCKED：成员给 leader 发消息，leader 发 `team.goal.blocked` 标记。见 F_20261110_1922 |
| `payload.py` | `SpawnPayloadBuilder` | spawn teammate 时的**跨进程 wire 格式**。输出键是 `TeamAgent.from_spawn_payload` 的公共契约——改这里的字段要同步改子进程入口 |
| `spawn_manager.py` | `SpawnManager` | teammate 进程生命周期：拉起 / 心跳 / 重启 / 取消。`restart_teammate`（容错 / 切 session）以 `initial_message=None` re-spawn——**恢复不 replay 首启指令**，见下方"初始消息只首启注入" |
| `recovery_manager.py` | `RecoveryManager` | 团队级容错：成员崩溃恢复、状态对齐；冷恢复跳过 `SHUTDOWN_REQUESTED` / `SHUTDOWN`，关闭收敛仍由成员 finalizer 负责 |
| `session_manager.py` | `SessionManager` | session checkpoint 读写、生命周期 |
| `stream_controller.py` | `StreamController` | runtime（NativeHarness/CLI runtime）输出转发 + 状态映射层。`start()` 挂 `_forward_outputs`（消费 `runtime.outputs()`→`_tag_chunk`→stream_queue+observers）+ 经 `subscribe(on_state=, on_round=)` 注册 phase/round 回调；不再驱动 round / 排 pending / 自重启（单 supervisor 模型接管）。`_map_state` RUNNING→BUSY、IDLE→READY+`_on_idle_settled`，并在这条边上维护 `state.idle_since`（IDLE 打戳 / RUNNING 清空）——自主停滞检测的计时源，见 [[F_65_runtime-idle-clock-stall-nudge]]；`_map_round` 走 EXECUTION_TRANSITIONS；transient retry（181001）在 `_handle_retry` swallow+重驱，exhausted/non-retryable 转发不再 raise；自动升级 chunk 为 `TeamOutputSchema` 并 `add_chunk_observer` fan-out；`emit_completion_and_close` 发完成标记 + 关流；`schedule_team_idle` / `cancel_team_idle` 管一个去抖 2s 的 `team.idle` 定时 task（至多一个 pending，先清引用再 cancel，`stop()` 与 `close_stream()` 两条 teardown 都取消，`CancelledError` 不 catch、done callback 取 exception——四条一起保证取消不泄露），到点先复查 `member_registry.is_idle()`、**再**经注入的 `task_board_probe`（leader 接 `TeamAgent.is_task_board_settled`，一次聚合 COUNT；非 leader 传 None 即跳过）确认任务板无非终态任务，两条都过才由 `emit_team_idle` 发标记**不关流**（团队只是安静了，随时可能被叫醒，见 [[F_74_leader-member-activity-and-team-idle]] / [[F_77_team-idle-requires-a-settled-task-board]]）；`_on_idle_settled` 依次经两个注入回调收尾——先 `member_startup_reconciler`（leader 接 `TeamAgent._reconcile_member_startup`，看板有活就补拉 UNSTARTED 成员，F_84），后 `request_completion_poll_callback`（触发 leader 完成评估）。**顺序是正确性必需**：拉起会让团队重新动起来，先判完成会把"成员正在起来"的团队判成已完成 |

## coordination/ — 唤醒循环

事件驱动的 wake-up 层：`EventBus` 收事件 → `EventDispatcher` 粗筛 → `AsyncCallbackFramework` 分发到 7 个固定场景 handler（lifecycle / member / message / task_board / stale_task / team_completion / workflow）+ 可选的 `ReliabilityHandler`（opt-in，见 [`coordination/AGENTS.md`](coordination/AGENTS.md)）。**自身不做决策**，handler 走三类 narrow protocol 触发行为：`AgentRoundController` 驱动 TeamHarness（round 控制），`TeamLifecycleController` 触发 TeamAgent 级生命周期（shutdown），`PollController` 直达 EventBus（poll 暂停/恢复）。详见 [`coordination/AGENTS.md`](coordination/AGENTS.md)。

## scheduling/ — 调度模式决策引擎（F_62）

leader 侧的调度分发 runtime，与 coordination 平齐：coordination 只唤醒不决策，本包只决策（开工 `start_task`、改派后补发交接、验票判定 `settle_review`、轮数/停摆升级、退场请求）且从不直接触碰其他成员的 round——所有成员交接都是 **leader 身份的邮箱消息**（投递即经 `auto_start_member` 幂等拉起离线成员）。仅当 `spec.dispatch_mode == "scheduled"`（静态配置）时 `CoordinationKernel.setup(role=LEADER)` 构造（休眠），团队物化（build_team 成功 / start 读到已有 team 行）时激活；wake 路径由 kernel 组合为 "coordination dispatch → scheduler.on_event"，leader 自发事件经 `SCHEDULER_SCAN` inner 回声可见。详见 [`scheduling/AGENTS.md`](scheduling/AGENTS.md) 与 `.agents/agent-docs/specs/agent_teams/S_22_scheduling-runtime.md`。

## 跨文件协作的几个关键点

- **同一 team 的 leader 和 teammate 不在同一进程**：`infra.py` 的 "per-process" 语义就来自这里。要让两边都看到的状态走 db / messager，不要走对象引用。
- **`payload.py` 的 wire 格式是公共契约**：`build_spawn_payload(...)` 的所有输出键 = `TeamAgent.from_spawn_payload` 的所有读取键，改一边必须改另一边。
- **stream_controller 不直接驱动 DeepAgent**：它管理 stream queue 和 round 状态；驱动 DeepAgent 的入口是 `team_agent.py` 的 `start_agent / steer / follow_up / deliver_input`。
- **初始消息只首启注入，空则不 send**（见 [`.agents/agent-docs/feature-impl/F_20260605_spawn-first-start-message-injection.md`](../../../.agents/agent-docs/feature-impl/F_20260605_spawn-first-start-message-injection.md)）：spawn 不再 fabricate `"Join the team and wait..."` 占位符；`TeamAgent.invoke` / `stream` 仅在 `raw_query` 非空时 `enqueue_user_input`（首轮 send），空 query（首启无 prompt / restart / recover / resume）只起来订阅、靠 `enqueue_initial_mailbox_poll` 的 `POLL_MAILBOX` 投递真实消息——`MessageHandler` 收件箱为空即不 send。`restart_teammate` 因此恒传 `initial_message=None`，不 replay DB 里的 `teammate.prompt`。例外：external CLI 成员（`external_cli_spawn`）仍自带 join prompt，未纳入此模型。
- **stream chunk 跨成员 fan-out**：每个 `StreamController` 在 chunk 进 queue 之前用 `_tag_chunk` 把 chunk 升级为 `TeamOutputSchema`（带 `source_member` + `role`），再 fan-out 给注册在 `_chunk_observers` 上的回调。inprocess 模式下，`SpawnManager._wire_inprocess_chunk_forward` 会把每个 spawn 出来的 teammate `StreamController` 上挂一个 forward observer——把 chunk 转投到 leader 的 `stream_queue`，让 `Runner.run_agent_team_streaming` 对外流出全成员 chunk。observer 抛错自动 detach 不阻塞主流；teardown 时由 `cleanup_teammate` 反注册。subprocess 模式不挂 observer（不同进程不共享对象），扩展点已留好（messager-driven observer）。

## 跟其他子目录的边界

- 真正干活的 LLM 在 `harness/deep_agent.py`，本目录只组装 + 调度。
- 跨 team 的对象池 / 派发 / 并发门禁在 `runtime/`（leader 进 pool 的唯一公共路径是 spec → `manager.activate`）。
- 三视角交互（GodView / Operator / HumanAgent）通过 `interaction/` 进 coordination；mention 解析在 `interaction/router.py` 不在 dispatcher。
