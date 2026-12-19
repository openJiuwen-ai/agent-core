---
id: D-20261109-2248-runtime-lifecycle
type: D
title: Team 运行会话与生命周期
slug: runtime-lifecycle
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-09'
updated: '2026-11-16'
archived-date: '2026-11-09'
domain: core
modules:
- agent-teams
tags: [team-lifecycle, session, runtime-pool]
scope: Agent Teams 的团队启动、会话恢复、空闲与完成信号、自动暂停、停止、显式清理及成员工作流收尾
supersedes: D-20261109-2238-idle-completion
related:
- SDD-0031
- D-20261109-1717-autonomous-task-board
- SDD-0015
- SDD-0018
- D-20261109-1431-native-harness-runtime
files: []
path_topic: runtime-lifecycle
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team 运行会话与生命周期

## 1. 设计定位与阅读说明

本文整理 Team Runner、运行时池、协调内核与持久化数据的边界，覆盖团队启动、会话接续、空闲与完成判断，以及流结束后的自动暂停、停止、显式清理与成员工作流的运行时边界。

## 2. 背景、目标与范围

团队名称、会话 ID、进程内运行实例和持久化团队记录有不同的生命周期。一次运行结束后，宿主可能要继续原会话，也可能要切到新会话。区分暂停、停止和删除，可以保留应当恢复的会话数据，并将数据删除限定在明确的操作入口。

范围包含 Runner 解析 spec、Manager 选择启动或恢复动作、空闲与整队完成信号、Leader 与成员运行收尾，以及临时 Leader 清理和宿主显式删除。模块职责与现行接口见 [Agent Teams 概览](../../../architecture/agent-teams/overview.md)、[架构](../../../architecture/agent-teams/architecture.md)、[运行时池与调度 S](../../../specs/agent_teams/S_06_runtime-pool-dispatch.md)和[协调协议 S](../../../specs/agent_teams/S_03_coordination-protocol.md)。

## 3. 设计约束、假设与待决问题

- 运行时池按团队名保存进程内条目，每个条目绑定当前会话。团队表记录团队是否存在，checkpoint 的团队命名空间记录会话内的配置及生命周期信息。恢复时分别检查这些来源。
- 公共启动、恢复及宿主管理操作走 Runner。Manager 选择动作和维护池条目，协调内核负责运行资源与会话绑定。成员运行的收尾由独立入口处理。
- 本设计沿用现有 Runner API、checkpoint 和团队表。没有额外设计假设或待决接口。

## 4. 总体方案与设计取舍

| 操作 | 判据与动作 | 可观察结果 |
| --- | --- | --- |
| 启动或恢复 | Runner 解析 spec，Manager 根据目标会话、团队表、checkpoint 和池条目选择创建、冷恢复、在新会话构建或从暂停恢复。 | 同一会话的暂停条目可复用。跨会话先撤下旧运行时，再按目标会话选择重建动作。 |
| 暂停 | 暂停协调，将匹配的池条目设为 `PAUSED`。 | 条目和持久数据保留，后续运行可恢复。 |
| 停止 | 停止匹配的协调运行时，成功后移除池条目。 | 会话 checkpoint、会话表和团队记录保留，后续可冷恢复。 |
| 清理或删除 | 临时 Leader 显式执行 `clean_team`，或宿主调用 `delete_agent_team`。 | 依据各自的入口条件和清理范围删除团队数据。 |

- **公共入口统一解析 spec。** 历史 factory 包装收敛后，由 Runner 接收调用，Manager 直接应用调度动作。F_03 记录的 `WARM_RECOVER` 与 `NEW_TEAM_IN_SESSION_WARM` 属历史行为。当前跨会话先停止旧实例，再按目标会话重建，代价是重新初始化运行时，避免把旧会话上下文和状态带入新会话。
- **结束运行和删除数据由不同操作触发。** 成员状态可用于观测、恢复和结算。全员退场也可能出现在 Leader 换一批成员之前，启动与成员事件处理都保留团队行。临时 Leader 和宿主分别通过显式入口发起清理。

## 5. 详细设计

### 5.1 入口解析与运行时选择

Runner 接受显式 `TeamAgentSpec` 或团队名。显式 spec 直接进入运行时选择。团队名先查进程内池条目的 spec，未取到时，才读取调用方传入会话的 checkpoint 命名空间。没有可用 spec 时返回 `AGENT_TEAM_CONFIG_INVALID`，首次启动由调用方显式提供 spec。checkpoint 中的序列化 spec 不含 `build_context`，依赖该上下文的调用方使用显式 spec 入口。 [Runner 解析](../../../../../openjiuwen/core/runner/team_runner.py)

Manager 在分派前检查池条目会话。条目属于其他会话时，先调用 `stop_team` 停止旧实例、移除条目。已有暂停实例若与请求的模型池或适用的模型策略不同，也会先停止再重建。随后按以下条件选择动作。 [运行时管理](../../../../../openjiuwen/agent_teams/runtime/manager.py) · [动作判定](../../../../../openjiuwen/agent_teams/runtime/dispatch.py)

| 动作 | 条件与效果 |
| --- | --- |
| `CREATE` | 首次创建，或团队行缺失但目标会话标记为 `pending_create` / `cleaned`，可按 spec 创建。 |
| `NEW_TEAM_IN_SESSION` | 团队行存在，目标会话没有该团队的命名空间，且无池条目。按 spec 构建实例并绑定新会话。 |
| `COLD_RECOVER` | 团队行与目标会话命名空间都存在，池里没有实例。从会话恢复 Leader，成员由 Leader 的协调启动流程恢复。 |
| `RESUME_FROM_PAUSE` | 同一会话存在可复用的 `PAUSED` 条目。复用 Agent，将条目设为 `RUNNING` 并重置交互门。 |
| 拒绝 | 同一会话已经运行时拒绝开启第二轮，正常追加输入走交互入口。团队行缺失且现有 checkpoint 不允许重建时拒绝孤立会话。只有池条目、缺少团队行及可重建依据时拒绝不一致状态。 |

公共 Runner 收到拒绝动作时，调用路径返回 `None`，流式路径直接结束，均跳过本次 Agent 调用。两条路径的 `return` 仍经过 `finally`。如果拒绝的是同会话重复启动，且原运行仍在池中，`finalize()` 可能按生命周期暂停或停止该运行。现有重复启动用例只断言第二条流为空及 Agent 调用次数。 [Runner](../../../../../openjiuwen/core/runner/team_runner.py) · [Manager 收尾](../../../../../openjiuwen/agent_teams/runtime/manager.py) · [重复启动用例](../../../../../tests/unit_tests/agent_teams/test_runner_team_runtime.py)

### 5.2 暂停、停止与 Runner 收尾

显式暂停与停止均按团队名和会话 ID 匹配池条目，匹配不到时返回 `False`。暂停在受支持的轮次边界挂起，Leader 将待恢复信息写入当前会话，Manager 保留池条目并标为 `PAUSED`。重复暂停已暂停条目可成功返回。同会话重新启动协调时，可继续进程内暂停的轮次。需要冷恢复时，只有 Leader 会按该会话的待恢复标记继续轮次。

**Team Leader 的轮次恢复编排。** §5.1 的恢复派发负责选择复用池内实例或从目标会话重建 Leader。是否继续一轮暂停的工作，由协调内核在会话绑定、Harness 与流启动、事件总线就绪后的 `start()` 末尾判定。

- 暂停流程中，只有 Leader 拥有已绑定的 Team 会话和团队名，且 Harness 处于 `PAUSED` 时，协调内核才通过 `runtime/metadata.py` 向当前会话的 `state["teams"][team_name]["pending_resume"]` 写入 `{"query": ...}`。该标记只保存发起轮次的 query，缺失时保存空字符串。收尾时 TeamHarness 尝试提交子会话，重建时从该子会话恢复上下文和任务计划。
- 启动末尾先检查 Harness 是否仍处于 `PAUSED`。命中时直接调用不带 query 的 `resume()`，从内存续跑，该分支早于角色检查。否则只有 Leader 读取所属团队的 `pending_resume`。没有有效的字典标记时结束恢复检查。有标记时将 query 转为字符串，缺失时传空字符串，由处于 `IDLE` 的原生 Harness 启动冷续轮。
- 两条路径均在 `resume()` 正常返回后尝试删除所属团队分桶中的这一键，无需等待任务链结束。即使底层空操作并正常返回，也会尝试清理。调用抛错时跳过该次清理。标记读写或清理异常会记录日志，读取异常按无标记处理。

**恢复入口。** 本节的 `pending_resume` 用于续跑 Leader 的原生轮次。后台工作流以 `run_id` 寻址，使用控制器暂停句柄或 Journal/WAL，宿主调用顺序见[§5.5](#55-成员工作流与运行时收尾)。独立协议宿主通过 `HarnessContext.checkpoint` 恢复 `native_v2` Turn，见[NativeHarness D §5.3](../D_20261109_1431_native-harness-runtime/design.md#53-native_v2-协议快照与恢复)。

原生续轮的状态与 query 语义见[NativeHarness 执行与恢复 §5.2](../D_20261109_1431_native-harness-runtime/design.md#52-team-leader-恢复)。[协调内核](../../../../../openjiuwen/agent_teams/agent/coordination/kernel.py) · [会话元数据](../../../../../openjiuwen/agent_teams/runtime/metadata.py) · [TeamHarness 会话装配](../../../../../openjiuwen/agent_teams/harness/team_harness.py) · [F_61「决策」](../../../features/agent_teams/F_61_cold-resume-across-stop-start.md#决策)

停止会撤下运行时，仍在执行的轮次走中止，存活队友标记为 `STOPPED`。成功后移除池条目，保留团队记录、会话表和 checkpoint。显式停止失败时保留池条目并传播错误，调用方可重试。 [运行时管理](../../../../../openjiuwen/agent_teams/runtime/manager.py) · [协调内核](../../../../../openjiuwen/agent_teams/agent/coordination/kernel.py)

Leader 的 Runner 在调用或流结束后执行 `finalize()`。持久团队常规路径暂停，临时团队或已请求退出的运行走停止并移除条目。外部停止已移除条目时直接返回。协调内核的 `finalize_round()` 负责释放当前轮的流控制器、Harness 和流队列。成员由 `finalize_member()` 单独收尾，成员实例不进入团队池，已有退场状态由对应写入方保留。 [Runner 收尾](../../../../../openjiuwen/core/runner/team_runner.py) · [运行时与成员收尾](../../../../../openjiuwen/agent_teams/runtime/manager.py)

### 5.3 显式清理与宿主删除

临时 Leader 可使用 `clean_team`。该路径要求除调用者外的成员已经 `SHUTDOWN`，团队仍拥有活动 Organization 时拒绝。删除团队行后立即调用 Leader 的清理回调，记录 `cleaned` 并置位 `team_cleaned`。成功置位后，Leader 在轮末优先关流，再由 Runner 完成临时运行时收尾。回调异常会记录日志，后续仍会尝试清理工作目录和发布团队清理事件。Leader 的关流依赖本地置位。 [临时团队工具门控](../../../../../openjiuwen/agent_teams/tools/tool_factory.py) · [清理实现](../../../../../openjiuwen/agent_teams/tools/team.py) · [Leader 回调](../../../../../openjiuwen/agent_teams/agent/team_agent.py) · [轮末关流](../../../../../openjiuwen/agent_teams/agent/stream_controller.py)

宿主调用 `delete_agent_team` 时显式传入团队及会话列表，由 `TeamRuntimeManager.delete_team()` 执行。默认 `force=False` 时，只要池里还有该团队条目就拒绝，包括 `PAUSED`。`force=True` 在条目存在时先停止该运行时，再进入删除流程。

传入非空会话列表时，全部会话的 checkpoint 已不存在会提前返回成功，跳过后续团队记录和目录清理。若仍有会话存在，至少要从其中一个恢复出可用的数据库配置，否则抛错。强制停止在该检查之前，删除失败时运行时可能已经停止。继续删除时，按会话 ID 删除动态表并释放 checkpoint，随后删除团队记录并清理标准工作目录。标准目录清理失败会记录日志。 [Runner 删除入口](../../../../../openjiuwen/core/runner/team_runner.py) · [池条目判定](../../../../../openjiuwen/agent_teams/runtime/pool.py) · [Manager 删除实现](../../../../../openjiuwen/agent_teams/runtime/manager.py)

### 5.4 团队空闲、完成与自动暂停

| 信号 | 权威判据 | 生产者、载体与结果 |
| --- | --- | --- |
| `team.idle` | 成员活动视图持续静止，且任务板没有非终态任务。空板可以通过。 | Leader 的 `StreamController` 发出带成员状态快照的流式标记，流保持开放。 |
| `TASK_LIST_DRAINED` | 非空任务板的任务全为终态。 | `TeamTaskManager` 向任务主题发布，携带任务数，供内部回调与清理逻辑消费。 |
| `TEAM_COMPLETED` | Leader 可评估，非空任务板全终态，非空成员名单全部 settled，且无阻塞完成的未读消息。 | Leader 的 `TeamCompletionHandler` 向团队主题发布，携带成员数与任务数。 |
| 流式 `team.completed` | 同一完成处理命中持久生命周期，且 Leader 流队列仍存在。 | Leader 先入队完成标记，再结束流。Runner 收尾后持久团队通常进入 `PAUSED`。 |

#### 成员活动与空闲标记

Leader 用自己的状态变化和其他成员状态事件更新成员活动登记，覆盖 Leader 自己。全员进入静止的边沿启动 2 秒去抖。活动恢复会取消待发标记，停止或关流也会取消定时器。静止集合包含 `UNSTARTED`、`ERROR` 和 `DORMANT` 等当前没有活动的状态。其中 `UNSTARTED` 与 `ERROR` 不属于整队完成使用的 settled 集合。 [活动登记](../../../../../openjiuwen/agent_teams/agent/team_agent.py) · [状态集合](../../../../../openjiuwen/agent_teams/schema/status.py)

定时器到点先复查成员登记，再用一次聚合查询确认任务板没有非终态任务。`COMPLETED`、`CANCELLED` 是任务终态。空板通过，`IN_REVIEW` 等开放状态或任务板查询失败会抑制本次标记。定时器由成员状态边沿驱动，任务板后续变化本身不会重新启动这次定时。队列存在时，Leader 发出带 `members` 和 `member_count` 的 `team.idle`，继续等待输入。 [去抖与流式标记](../../../../../openjiuwen/agent_teams/agent/stream_controller.py) · [任务终态定义](../../../../../openjiuwen/agent_teams/tools/database/graph.py)

#### 任务板清空与整队完成

任务完成、验收通过、单项取消或批量取消后，任务管理器检查任务板是否非空且全终态。满足时可重复报告 `TASK_LIST_DRAINED`，消费者负责幂等。成员活动和未读状态不参与这一步。接收端调用已登记回调，Leader 还会尝试清理本轮未产生提交的工作树。 [任务管理器](../../../../../openjiuwen/agent_teams/tools/task_manager.py) · [完成处理器](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/team_completion.py)

`POLL_TASK` 中仅 Leader 评估整队完成。Leader 仍有在途轮次、Agent 正在运行或有待处理的中断时跳过。本轮运行时进入空闲后，会先补偿应启动的成员，再请求完成评估。评估依次读取任务、成员和消息。任务板须非空且全终态，成员查询读取全队名册，包含 Leader；实现要求查询结果非空且所有返回成员均须处于 `READY`、`PAUSED`、`STOPPED`、`SHUTDOWN` 或 `DORMANT`。 [完成处理器](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/team_completion.py) · [完成判定](../../../../../openjiuwen/agent_teams/tools/team.py)

未读检查包括直发及广播，排除 `SHUTDOWN` 和 `DORMANT` 成员。普通广播按成员读水位检查除发送者外的有效接收者，群聊广播只计被明确 `@` 且非 `passive_human` 的有效接收者。判定通过后尝试清理工作树并发布 `TEAM_COMPLETED`。同一完成边沿只处理一次，后续评估观察到条件失效，或冷启动、恢复进入新周期时，重新允许处理。总线发布失败会记录日志，完成处理仍可继续进入持久团队的流收尾。 [未读查询](../../../../../openjiuwen/agent_teams/tools/database/message_dao.py) · [运行周期](../../../../../openjiuwen/agent_teams/agent/coordination/kernel.py)

#### 持久团队自动暂停与临时团队收尾

持久团队完成处理按 `team.completed`、`None` 的顺序写入 Leader 队列。完成标记携带成员数和任务数，`None` 让 Leader 流消费结束。队列已不存在时跳过这两项写入。内部总线事件和公开流标记来自同一次完成判断，流收尾由完成处理器直接发起。 [流结束入口](../../../../../openjiuwen/agent_teams/agent/stream_controller.py)

Runner 在流的 `finally` 中调用 `TeamRuntimeManager.finalize()`，沿 §5.2 统一收尾。持久团队暂停协调成功后清空工作区缓存的驻留值并标记池条目为 `PAUSED`。收尾异常只记日志，流式完成标记本身无法确认池状态。 [Runner](../../../../../openjiuwen/core/runner/team_runner.py) · [运行时池收尾](../../../../../openjiuwen/agent_teams/runtime/manager.py)

临时团队也可以发布 `TEAM_COMPLETED`。它的完成处理分支保留 Leader 流，Leader 成功执行 `clean_team` 后由成功回调设置 `team_cleaned`，轮末优先检查该标志并结束流。成员输出的观察者可把带 `source_member` 与 `role` 的 chunk 转发给 Leader，成员队列的 `None` 由该成员自己的流消费。相关历史依据仅限第 11 节指定章节。 [清理回调](../../../../../openjiuwen/agent_teams/tools/team.py) · [成员输出转发](../../../../../openjiuwen/agent_teams/agent/spawn_manager.py)

### 5.5 成员工作流与运行时收尾

本节维护 Team 会话如何接入工作流控制器，以及模型轮、协调周期与成员拆除对后台 run 的影响。工具开放、共享编排设施、执行者归因、宿主的恢复转交与人类交互仍由 [Teammate SwarmFlow 编排 D（SDD-0031）](../../proposals/D_20261027_teammate-swarmflow-orchestration/design.md) 维护。run 的恢复入口、pause/seal 及持久记录见 SwarmFlow 中断恢复 D（原入口待配套交付）。

- **会话控制器的注入。** 宿主可向 Leader 流式入口传入 `background_task_controller`。Runner 在激活并发出就绪帧后，将它挂到 Leader，再驱动含输入或无输入的 Team 流。同进程 teammate 在 `configure()` 后复用 Leader 持有的同一控制器。`TeamHarness` 保存该引用，原生 Harness 重建时重新挂载。支持的外部 CLI 发起路径由 Team 进程内的 `ExternalSwarmflowHost` 接收同一控制器。未注入时，启动的 run 不进入这份会话注册表。工作流 backend 就绪后按 `run_id` 注册，句柄记录宿主成员名和 `session_id`，执行退出时注销活动句柄。 [Runner 流式入口](../../../../../openjiuwen/core/runner/team_runner.py) · [同进程成员接线](../../../../../openjiuwen/agent_teams/spawn/inprocess_spawn.py) · [Harness](../../../../../openjiuwen/agent_teams/harness/team_harness.py) · [外部 CLI 接线](../../../../../openjiuwen/agent_teams/spawn/external_cli_spawn.py) · [工作流注册](../../../../../openjiuwen/agent_teams/workflow/tool_swarmflow.py)
- **模型轮与协调周期。** 工作流提交后由发起方的异步工具运行时执行。普通模型轮结束时，仍存活的宿主可以通过 `send(immediate=False)` 接收完成或失败的后续输入。关闭 Team 流进入 `CoordinationKernel.finalize_round()` 时，原生路径调用 `TeamHarness.stop()`，它不主动调用 `stop_by_owner`，但底层 `NativeHarness.stop()` 会取消仍在飞的异步工具。该普通取消本身不会给工作流设置 pause/stop 原因，需要跨协调周期接续时，宿主可先显式暂停再恢复，也可按持久化记录走冷启动入口。 [协调收尾](../../../../../openjiuwen/agent_teams/agent/coordination/kernel.py) · [原生 Harness](../../../../../openjiuwen/agent_teams/harness/native_harness.py) · [工作流取消](../../../../../openjiuwen/agent_teams/workflow/tool_swarmflow.py)
- **团队暂停、停止与工作流控制分工。** `Runner.pause_agent_team` 和 `Runner.stop_agent_team` 负责 Team 运行时及池状态。若宿主要在拆掉当前运行周期前保留工作流的进程内恢复入口，应先调用控制器的 `pause(None)`，再暂停 Team。若要显式停止会话内全部工作流，应先调用控制器的 `stop(None)`，再停止 Team。两者均通过控制器设置中止原因、关闭工作流 avatar 会话、请求取消顶层任务，并有界等待退出。暂停把活动句柄移到待恢复表。停止活动 run 进入工作流的停机路径。已经暂停的 run 只丢弃进程内句柄，不补写 seal。 [Runner 管理入口](../../../../../openjiuwen/core/runner/team_runner.py) · [控制器](../../../../../openjiuwen/agent_teams/runtime/background_task_controller.py)
- **成员显式退场与拆除。** 原生成员的 `shutdown_self()` 在取消成员流之前按成员名调用 `stop_by_owner(include_paused=True)`。`TeamHarness.dispose()` 也在释放原生 Harness 前尝试同样的清理。该路径只处理该成员的活动 run 与已暂停句柄，其他成员的 run 不受影响。没有控制器或成员名时直接继续收尾，控制器异常只记录日志。退场可按成员策略写成 `SHUTDOWN` 或 `DORMANT`，Team 数据的删除仍走 §5.3 的显式入口。 [成员退场](../../../../../openjiuwen/agent_teams/agent/team_agent.py) · [Harness 拆除](../../../../../openjiuwen/agent_teams/harness/team_harness.py)

若续跑的是 Leader 暂停的原生轮次，使用[§5.2 的会话恢复编排](#52-暂停停止与-runner-收尾)。普通关流时的发送确认由[Harness 关停规约](../../../specs/agent_teams/S_18_harness-interaction-contract.md#runcontext-类型边界)保护，工作流收尾记录仍由控制器和引擎各自处理。

Web/TUI 组合 Team 与工作流控制入口的历史设计见[SDD-0018 §4.6 的宿主操作对照](../D_20260905_swarmflow-team-runtime-binding/design.md#46-操作--team--controller-接口总览)，当时的恢复宿主设计见[SDD-0018 §5.4 的恢复设计沿革](../D_20260905_swarmflow-team-runtime-binding/design.md#54-两路恢复的分工session-级票据纯数据vs-盘上账本宿主--当前-cycle-的-launcher)。

## 6. 影响面与实施设计

| 实施单元 | 责任与依赖 | 验证入口 |
| --- | --- | --- |
| Runner 入参与调度 | 解析 spec 后交给 Manager，按团队行、会话命名空间与池条目选择动作。 | V-01、V-02 |
| 运行收尾 | Runner 触发收尾，Manager 维护池状态，内核执行暂停、停止和资源释放。 | V-03 |
| 显式清理和删除 | 临时 Leader 处理工具清理后的流结束，宿主按指定会话清理持久数据。 | V-04、V-05 |
| 成员工作流与运行时收尾 | 宿主传入会话控制器，成员复用该控制器，工作流控制与 Team 生命周期分别按各自入口执行。 | V-11、V-12 |

各入口和数据格式沿用现有契约。本文关联十一份历史 F，当前运行语义以代码和相应 S 为准。

## 8. 验证设计与通过条件

| 编号 | 操作与通过条件 | 验证入口 |
| --- | --- | --- |
| V-01 | 用显式 spec 首启。随后分别构造池命中、池缺失但会话持有 spec、两处均缺失的名称启动请求，确认依次使用池、会话或返回配置错误。 | [Runner 运行时用例](../../../../../tests/unit_tests/agent_teams/test_runner_team_runtime.py) |
| V-02 | 比较同会话暂停恢复、跨会话启动、池缺失时冷恢复和重复启动。同会话可复用，跨会话先移除旧实例，冷恢复重新构建 Leader。同会话运行中重复启动时，分别观察第二次调用的输出和已有池条目的收尾。 | [Runner 调度用例](../../../../../tests/unit_tests/agent_teams/test_runner_team_runtime.py) |
| V-03 | 分别结束持久团队和临时团队的 Leader 流，并覆盖外部先停止的情况。观察池条目保留为 `PAUSED`、被移除或已不存在时直接返回，核对显式停止后 checkpoint 和团队记录仍可用。 | [Runner 收尾用例](../../../../../tests/unit_tests/agent_teams/test_runner_team_runtime.py) |
| V-04 | 让成员全部退场，确认团队行仍可恢复。再由临时 Leader 显式清理，验证前置检查、删除后置位及轮末关流。 | [协调用例](../../../../../tests/unit_tests/agent_teams/test_team_agent_coordination.py) · [清理入口](../../../../../openjiuwen/agent_teams/tools/team.py) |
| V-05 | 分别用运行中、已暂停和已停止的池状态调用宿主删除。默认拒绝前两种，强制删除先停止运行时。对已无池条目的团队，分别验证会话均已释放时提前返回、无法解析数据库配置时抛错、正常条件下清理会话和团队数据。 | [显式删除用例](../../../../../tests/unit_tests/agent_teams/test_runner_team_runtime.py) |
| V-06 | 控制去抖时钟。全员静止且空板或全终态时可读到空闲快照，流仍可继续消费。窗口内恢复活动、关流、仍有 `IN_REVIEW` 或任务板探测失败时抑制标记。 | [成员活动与去抖用例](../../../../../tests/unit_tests/agent_teams/agent/test_member_activity.py) |
| V-07 | 使最后一项任务进入终态，同时保留运行中成员或阻塞的未读消息。任务主题可收到 `TASK_LIST_DRAINED`，Leader 仍不会发出整队完成。空板不会发出任务板清空事件。 | [任务管理器用例](../../../../../tests/unit_tests/agent_teams/test_task_manager.py) · [完成判定用例](../../../../../tests/unit_tests/agent_teams/test_team.py) |
| V-08 | 对满足条件的 Leader 重复投递评估，再使完成条件失效后恢复。每个观察到的完成边沿最多触发一次。普通广播或群聊有效提及的未读阻塞完成，群聊未提及的广播及休眠、关停成员的未读不阻塞。 | [协调处理用例](../../../../../tests/unit_tests/agent_teams/test_team_agent_coordination.py) · [群聊用例](../../../../../tests/unit_tests/agent_teams/test_group_conversation.py) |
| V-09 | 让持久团队完成，消费 Leader 流并等待 Runner 收尾。确认完成标记先于结束哨兵，收尾成功后池条目为 `PAUSED`。另覆盖已请求退出与池条目已移除。 | [流队列用例](../../../../../tests/unit_tests/agent_teams/test_stream_controller.py) · [运行时池收尾](../../../../../openjiuwen/agent_teams/runtime/manager.py) |
| V-10 | 临时团队满足完成条件后继续消费 Leader 流，再让 Leader 成功执行 `clean_team`。确认完成处理不触发持久团队关流分支，成功清理后由轮末关流。结束单个成员流时，Leader 流仍可消费其他成员输出。 | [临时团队协调用例](../../../../../tests/unit_tests/agent_teams/test_team_agent_coordination.py) · [成员流式约定](../../../specs/agent_teams/S_05_member-spawn-and-stream.md) |
| V-11 | 让宿主传入控制器并启动同进程成员，检查同一实例在成员 configure 后挂载，成员 run 注册在共享控制器；未注入时跳过注册。对仍有活动工具的原生路径分别核对模型轮完成和 Harness 停止的调用边界。 | [控制器接线用例](../../../../../tests/unit_tests/agent_teams/agent/test_teammate_controller_attach.py) · [轮次与后台工具入口](../../../../../openjiuwen/agent_teams/harness/native_harness.py) |
| V-12 | 用两个成员的 run 检查会话控制器的暂停与恢复、停止活动 run、丢弃已暂停句柄。成员显式退场在流取消前按 owner 清理，保留其他成员的 run；拆除时的控制器异常不阻断收尾。 | [控制器用例](../../../../../tests/unit_tests/agent_teams/runtime/test_background_task_controller.py) · [成员退场用例](../../../../../tests/unit_tests/agent_teams/agent/test_shutdown_stops_owned_runs.py) |

## 9. 设计风险与已知限制

池状态只描述当前进程里的运行实例。会话恢复还受 checkpoint 和团队记录约束，宿主删除的影响范围由传入会话及实现管理的团队目录决定。数据库、checkpoint 和文件清理分步执行，文件清理可能只记录失败。

- 空闲依赖成员活动边沿与延时检查，完成依赖 Leader 在可评估时读取任务、成员和消息。四种信号没有固定的先后链，完成判定也没有跨这三类数据的事务快照承诺。
- 任务板清空报告可能重复。整队完成的去重是 Leader 运行周期内的边沿判断，总线投递失败会记录日志。流式完成标记表达本轮完成，池中 `PAUSED` 表达后续收尾结果。

## 10. 按日期记录的评审与设计修订

草案按已确认的补建范围整理。

- 2026-11-09，本会话用户确认设计正文，按当前代码已实现的范围归档。实施与历史验证依据见第 11 节。

- 2026-11-13，按本会话确认合并空闲、完成与自动暂停。新增范围见 §5.4，原归档记录继续对应当时的设计范围。

- 2026-11-13，将 teammate 工作流设计中与 Team 会话控制器及运行时收尾重叠的部分收敛到 §5.5。原实施归属与历史验证见[Teammate SwarmFlow 实施记录](../../../features/agent_teams/F_20261030_2012_teammate-swarmflow-orchestration.md#验证结论)。

## 11. 参考与交接

直接实施记录及历史验证证据

- [F_03 公共生命周期入口收敛](../../../features/agent_teams/F_03_drop-factory-lifecycle-wrappers.md)
- [F_06 团队名与旧会话恢复](../../../features/agent_teams/F_06_name-old-session-recover.md)
- [F_05 生命周期收尾迁移](../../../features/agent_teams/F_05_lifecycle-finalize-relocation.md)
- [F_10 临时团队清理后关流](../../../features/agent_teams/F_10_temporary-leader-clean-team-stream-end.md)
- [F_81 显式解散边界](../../../features/agent_teams/F_81_disband-requires-explicit-intent.md)

[F_01 的 Session 绑定状态](../../../features/agent_teams/F_01_coordination-protocol-cleanup.md#session-绑定状态)仅用于说明会话 ID 和会话对象的绑定范围。后续若调整运行入口、恢复或清理条件，按第 6 节的职责和第 8 节的通过条件核对，实际实施与验证记录归关联 F。

### 实施归属补充

- [Coordination Protocol Cleanup](../../../features/agent_teams/F_01_coordination-protocol-cleanup.md)。协调层在 `EventBus.start()` 绑定唤醒回调，`SessionManager` 分别处理绑定、释放和解绑。
- [Leader Member Status Tracking](../../../features/agent_teams/F_11_leader-member-status-tracking.md)。运行装配建立成员句柄。成员行缺失时状态写入返回 false；仅实际状态变更走既有事件发布路径。

当前实现入口 [session_manager.py](../../../../../openjiuwen/agent_teams/agent/session_manager.py) · [event_bus.py](../../../../../openjiuwen/agent_teams/agent/coordination/event_bus.py) · [team_agent.py](../../../../../openjiuwen/agent_teams/agent/team_agent.py) · [member.py](../../../../../openjiuwen/agent_teams/agent/member.py)。

### 空闲、完成与自动暂停的实施依据

- [F_74 Leader 成员活动与团队空闲](../../../features/agent_teams/F_74_leader-member-activity-and-team-idle.md)
- [F_77 团队空闲要求任务板结清](../../../features/agent_teams/F_77_team-idle-requires-a-settled-task-board.md)
- [F_07 团队完成事件](../../../features/agent_teams/F_07_team-completion-events.md)
- [F_21 团队完成后自动暂停](../../../features/agent_teams/F_21_team-completion-auto-pause.md)
- [原 Team 空闲、完成与自动暂停 D](../D_20261109_2238_idle-completion/design.md)保留原设计与验证条件。

- F_10 的决策第 1、2 节说明[清理成功同步置位](../../../features/agent_teams/F_10_temporary-leader-clean-team-stream-end.md#1-在-clean_team-完成处同步置位而非依赖-teamcleanedevent-事件)和[轮末关流](../../../features/agent_teams/F_10_temporary-leader-clean-team-stream-end.md#2-round-end-判断作为最高优先级终止条件)。
- F_02 的 [TeamOutputSchema](../../../features/agent_teams/F_02_member-attributed-streaming.md#teamoutputschema新增)及[决策第 4 节](../../../features/agent_teams/F_02_member-attributed-streaming.md#4-none-sentinel-不跨成员传播)说明成员输出归属和结束哨兵的边界。

成员工作流的生命周期对照见 [Teammate SwarmFlow 编排 D（SDD-0031）](../../proposals/D_20261027_teammate-swarmflow-orchestration/design.md#3-run-生命周期与控制面)，历史验证见[Teammate SwarmFlow 实施记录](../../../features/agent_teams/F_20261030_2012_teammate-swarmflow-orchestration.md#验证结论)。

<a id="related-bugfix-records"></a>
## 相关修复记录

以下 B 仅关联各条列明的现有机制修复，独立于直接实施 F 清单；不改变 F/P 归属、设计生命周期或历史审批与验证结论。

- [团队中断关闭流后无恢复入口：裸文本恢复静默失效，recovery 流伪造 "None" 轮次](../../../bugfix/agent_teams/B_07_team-interrupt-resume-entry-and-leader-ready.md)（B_20261107_1702_agent-teams-team-interrupt-resume-entry-and-leader-ready）：无输入启动运行时、会话绑定和恢复派发；就绪后再由调用方交付中断答案。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../D_20260608_swarmflow-durable-run-recovery/design.md#46-恢复入口与运行记录`
- `../../../bugfix/B_20261020_team-interrupt-resume-entry-and-leader-ready.md#bugfix-design-association`
