---
type: B
id: B_20261214_2030_trajectory_window_reclamation
title: '#2691 轨迹窗口驻留与续聊恢复'
author: zhanglongmin
author_email: zhanglongmin@huawei.com
created: 2026-12-14
updated: '2026-12-15'
modules:
- extensions/observability
- harness
- agent_teams
files:
- openjiuwen/extensions/observability/span_context.py
- openjiuwen/extensions/observability/trajectory_events.py
- openjiuwen/extensions/observability/runtime.py
- openjiuwen/harness/observability/run_span.py
- openjiuwen/harness_providers/trajectory.py
- openjiuwen/agent_teams/runtime/manager.py
- openjiuwen/core/controller/modules/task_scheduler.py
- tests/unit_tests/core/controller/test_task_scheduler_race.py
designs: []
design_note: 本文记录 Core 轨迹窗口回收、续聊协议、OTel 导出过滤和待验证项。
tags:
- otel
- trajectory
- memory
- session-lifecycle
---

# #2691 轨迹窗口驻留与续聊恢复

关联 [Agent Core #2691](https://gitcode.com/openJiuwen/agent-core/issues/2691)。修复前，Core 按会话和主体维护窗口，清理仅覆盖进程级重置。该状态的驻留是已定位的增长路径，尚未量化它在整体 RSS 增长中的占比。Core 修复已进入工作区，跨仓回放和压测仍待执行。

## 1. 现象、已知原因与边界

[Agent Core #2691](https://gitcode.com/openJiuwen/agent-core/issues/2691) 的企业版压测以 5 并发反复创建会话，每个会话只发一次「你好」。配置开启 OTel，使用 `file` 导出，关闭本地轨迹库和诊断。前 323 个会话中，观测开启组的热 Pod RSS 增加约 403 MiB，关闭组增加约 291–292 MiB。这个差值衡量整条观测链路的影响，无法分摊到单张状态表。关闭观测后仍有明显增长，整进程的其余增长另行定位。

Core 的 `advance_context_window()` 按 `(session_id, subject_id)` 保存上一版窗口 ID 和逐消息 JSON，用于生成上下文增量。轻量的事件序号和其他计数也随主体维护。修复前，上传、文件导出完成及 Swarm 回收单个 adapter 均不释放对应窗口。这张表与用于共享 OTel 属性正文的内容寻址 Registry 各有生命周期。 [窗口状态和整表重置](../../../../../openjiuwen/extensions/observability/span_context.py) · [上下文事件生成](../../../../../openjiuwen/extensions/observability/trajectory_events.py)

本 B 记录 Core 的窗口回收、续聊协议与 OTel 导出范围，承接 [SDD-0022](../../../designs/proposals/D_20260915_trajectory-observability-framework/design.md) 的窗口语义，并调整 [SDD-0023](../../../designs/proposals/D_20260915_trajectory-export-langfuse-otel/design.md) 的导出事件范围。单 Agent 与 Web 场景的联调、建会与 Stop、SQLite 去重和回放验收见 JiuwenSwarm 的 `B_20261214_2030_trajectory_window_integration`。

## 2. 身份与回收策略

- `session_id` 是轨迹归属会话。嵌套执行的本地运行会话 ID 可能与它不同。
- `subject_id` 是会话内拥有独立窗口和事件序列的执行主体。普通 Agent 未显式声明主体时使用 `semconv.py` 中的 `DEFAULT_EXECUTION_SUBJECT_ID`（`main`）。Team 成员和 Reviewer 的主体 ID 包含 `team_name`。嵌套子 Agent 等主体可能使用其他 ID 格式，因此 Team 根据运行实例登记的归属收集主体，避免靠字符串前缀漏清。 [Team 主体定义](../../../../../openjiuwen/agent_teams/agent/team_agent.py)
- Core 以主体当前执行的终态作为窗口释放入口。只有外层调度已确认本次执行不会启动下一轮 ReAct、实际轨迹生产者已退出且末次事件已提交，才允许清理。清理由持有窗口的 Worker 执行，按主体和执行令牌核对所有权。
- 回收主体时一并释放窗口和该主体的轨迹顺序状态，避免空索引继续随会话数增长。请求编号、压缩编号等关联表须先核对生产者与读端的连续性约束，再决定是否同批释放或从持久化恢复。

## 3. 生命周期接线

三个运行时各自确认执行终态，携带原执行令牌通知 `span_context.py` 中的同一个底层释放方法。

| 场景 | 触发位置与范围 |
|---|---|
| 单 Agent | `DeepAgent` 负责确认单 Agent 执行结束。**直接调用结束**时，`invoke()` / `stream()` 完成本次执行收尾后通知，覆盖绕过外层任务循环的单轮调用。有待执行的 `SESSION_SPAWN` 时保留窗口，否则等待对应 controller 停止。**交互式执行结束**时，`_supervisor_loop()` 处理 follow-up 后，由 `_close_idle_output_if_finished()` 在 `_interaction_control_lock` 内确认没有待执行任务、活跃回合或 ACTIVE Goal，再通知释放。只失去输出消费者时仍可等待唤醒。**强停**时，`_stop_interaction_locked()` 取消实际任务并等待生产者收尾后通知同一入口。 [直接调用](../../../../../openjiuwen/harness/deep_agent.py#L4111) [controller 收尾](../../../../../openjiuwen/harness/deep_agent.py#L3813) [交互式结束判断](../../../../../openjiuwen/harness/deep_agent.py#L5361) [强停](../../../../../openjiuwen/harness/deep_agent.py#L4878) |
| 原生 Team 成员 | `NativeHarness` 负责确认原生成员执行结束。**正常结束**时，`_on_round_done()` 按 `round_id` 对应本轮，`_settle_round_done()` 确认没有失败重试、待投递消息、follow-up、Goal 或剩余任务，进入执行终态后通知。暂停和仍会续跑时保留窗口。同一执行的异步工具尚在运行或回送结果时，原生成员进入 IDLE 仍保留原令牌，后续轮次继续使用该令牌。最后一个相关任务退出后，成员仍空闲且无待执行轮次时释放窗口。**立即取消或 Stop** 时，`_on_abort()` 或 `stop()` 在实际调度任务和轨迹生产者退出后通知同一入口。Stop 的 `TERMINATED` 转换可能早于 controller 收尾，释放要等实际收尾完成。 [正常结束与续跑](../../../../../openjiuwen/agent_teams/harness/native_harness.py#L1365) [立即取消](../../../../../openjiuwen/agent_teams/harness/native_harness.py#L1184) [Stop 收尾](../../../../../openjiuwen/agent_teams/harness/native_harness.py#L478) |
| 三方 Team 成员 | `ExternalHarnessMemberRuntime` 在 provider 启动时登记令牌，由事件泵携带。**正常转入 `IDLE` 时保留窗口**，供当前 provider 继续接收输入。**停止时**，等 provider 和事件泵退出、recorder 完成收尾后，按原令牌释放窗口。Stop 抛错或取消时，若尚未确认 provider 停止或事件泵退出，则保留窗口，重试 Stop 或 Dispose 后按原令牌回收。 [Provider 空闲判定](../../../../../openjiuwen/harness_providers/base.py#L487) [成员停止收尾](../../../../../openjiuwen/agent_teams/external/member_runtime.py#L672) [历史消息来源恢复](../../../../../openjiuwen/harness_providers/trajectory.py#L247) |

直接调用一次 `ReActAgent.invoke()` 或 `stream()` 的入口，由实际执行范围终止时调用同一释放逻辑。被 DeepAgent 或 Team 外层循环托管时，内层 `finally` 只注销本次 ReAct 生产者，释放由外层决定。 [ReAct 内层收尾](../../../../../openjiuwen/core/single_agent/agents/react_agent.py#L3803)

三方成员只有在模型请求输入已观察且消息非空时才会写入窗口。现有 recorder 的 `_finish_turn()` 和 `close()` 负责结束 span。 [窗口提交](../../../../../openjiuwen/harness_providers/trajectory.py#L505) [Recorder 收尾](../../../../../openjiuwen/harness_providers/trajectory.py#L348)

Team Stop 后，同一会话续聊时，已释放窗口的主体开启新 epoch，首条窗口提交携带完整基线。 [Core Team Stop](../../../../../openjiuwen/agent_teams/runtime/manager.py)

### 3.1 共用的执行令牌与窗口释放

在 `openjiuwen/extensions/observability/span_context.py` 中集中管理执行令牌、活跃轨迹生产者、窗口与主体级顺序状态，复用 `_trajectory_subject_state_lock`。`ExecutionSubject` 继续承载稳定的主体身份。执行令牌单独标识一次执行，由运行时传给调度任务、回调与 recorder。三个运行时各自报告终态，底层方法统一校验并删除窗口。 [窗口状态和锁](../../../../../openjiuwen/extensions/observability/span_context.py#L534) [执行主体](../../../../../openjiuwen/harness/execution_subject.py#L15)

1. **在当前执行准入时登记所有权。** Core 为 `(session_id, subject_id)` 的每个外层执行范围分配不可复用的执行令牌，在调度任务和首条窗口提交之前登记。同一次执行内部的后续 ReAct 或排队的三方 turn 沿用令牌。独立准入的新执行取得新令牌，回调和后台生产者携带各自原令牌。三方成员的判断与 provider 新输入准入协调。 [三方新输入入队](../../../../../openjiuwen/harness_providers/base.py#L375)
2. **在同一同步边界内确认终态并释放。** 外层确认不会续跑后，凭原令牌提交结束。末次事件已提交、当前令牌仍匹配且该主体没有其他活跃生产者时，才原子移除窗口与对应顺序状态。令牌不匹配时只注销旧执行。重复收尾幂等，迟到的窗口更新同样校验令牌。
3. **有活跃生产者时延后。** 若后台工作或压缩回调尚未退出，以原令牌标记待释放，最后一个生产者退出时重新校验。任务取消或停止也走该规则。执行与生产者登记随生命周期释放，避免保留新的常驻索引。

## 4. 续聊和读端契约

1. 同一主体续聊沿用原 `session_id` 和 `subject_id`。回收后首次写事件时给该主体分配新 `sequence_epoch`，从 1 发号。Core 按 `(session_id, subject_id)` 保存 epoch 和序号。`advance_context_window()` 与 `next_trajectory_subject_position()` 共用这套分配，窗口提交、压缩和其他 v2 事件在同一主体的同一 epoch 内单调发号。释放一个主体时，其他主体继续使用各自的 epoch 和序号。旧 epoch 已生成的事件保持原身份，读端按主体、epoch 和序号处理。 [当前序号分配](../../../../../openjiuwen/extensions/observability/span_context.py)
2. 新 epoch 的首个窗口提交携带完整基线，后续提交增量。续聊沿用历史消息的稳定 `message_id`，新的用户消息取新 ID。即使两次都发「你好」，也应显示两条。三方成员再次执行时沿用 Worker 重启后的行为，原有轨迹记录仍可读取，旧用户消息在新基线里可能归为普通上下文。来源标记跨重建恢复不属于本次回收范围。
3. Core 提供完整基线和后续差分供本地轨迹消费者重建窗口。Web 如何比较跨 epoch 的消息、处理零变化和回放归档，由 JiuwenSwarm 的 `B_20261214_2030_trajectory_window_integration` 维护。

### 4.1 OTel 导出范围

Core 继续生成 `context.window.commit`，JiuwenSwarm 的本地轨迹消费者照常接收并写入 SQLite，供 Web 轨迹与 SQLite 归档回放。OTel 导出在 Core 的导出 processor 入口、进入 exporter 队列前按 `openjiuwen.trajectory.event_kind == "context.window.commit"` 过滤。过滤覆盖普通差分、重启或回收后的完整基线以及上下文压缩后的窗口提交。独立的模型调用、工具调用和 `compaction.completed` 等事件照常导出。实现时覆盖所有对外导出注册入口，包括配置构建的 exporter 和注入的 exporter。 [导出分流和注册入口](../../../../../openjiuwen/extensions/observability/runtime.py) · [窗口事件生成](../../../../../openjiuwen/extensions/observability/trajectory_events.py)

新写入的 OTel `traces-*.jsonl`、OTLP HTTP/gRPC 和 Langfuse 记录将不再包含窗口提交。只依赖这些 OTel 数据的消费者无法再用新数据重建窗口基线和差分，仍可使用模型、工具和压缩等其余 span。上线前核对是否存在依赖该事件的独立下游。历史导出文件沿用现有保留策略。SQLite 中的基线正文按 JiuwenSwarm 的 `B_20261214_2030_trajectory_window_integration` 去重。

## 5. 修复方案与实施顺序

单 Agent 和 Team 成员在 Core 确认当前执行不会再启动 ReAct 后，按执行令牌释放自己的窗口。同一次执行内的多轮 ReAct 继续用现有差分，之后独立执行的首条窗口提交生成完整基线。验证时记录窗口驻留、基线次数以及 SQLite 每轮新增字节。

先在 `span_context.py` 实现执行令牌、主体级 epoch 和统一的条件释放，再接入三个运行时的执行终点，核对正常结束、取消和强停都能通知同一底层方法。OTel 导出过滤可单独交付，验证同一事件仍交给本地轨迹消费者。

## 6. 待验证项目

| 场景 | 通过条件 |
|---|---|
| 取消、失败、强停、Team Stop、ReleaseSession、adapter 回收 | 逐条确认实际执行和轨迹生产者退出后均进入 Core 统一收尾。未覆盖的入口补齐结束通知，窗口释放由统一入口按原执行令牌处理。 |
| 同一 session 下有多支 Team，只 Stop 其中一支，或执行 ReleaseSession | 成功停止的执行经统一终态释放，其他活跃执行和停止失败的执行继续持有窗口。核查外部成员、跨 Worker 和 pending 释放均能收尾。 |
| 单 Agent 或 Team 成员一次执行包含多轮 ReAct | follow-up、Goal、任务计划继续或失败重试时保留窗口。确认无下一轮且生产者退出后才释放，末次事件仍可读。 |
| 同一主体的新执行先准入，旧执行之后结束或收到迟到回调 | 覆盖新执行尚未写首条窗口与已写入两种时序。旧令牌失配时跳过清理及迟到更新。重复终态通知不得覆盖或清除新窗口。 |
| 三方成员转入 IDLE 或执行中途被停止 | IDLE 和有排队 follow-up 时均保留窗口。停止等待 provider 和 recorder 收尾后释放窗口，即使窗口包含 `external_user` 标记。Stop 抛错或取消时，已确认 provider 停止、事件泵退出且 recorder 已关闭才能释放；否则保留到后续 Stop 或 Dispose 重试确认。成员重建走新 epoch，旧令牌不得清掉新窗口。 |
| 同一主体回收后续聊，另一主体同时运行 | 续聊主体身份保持，新 epoch 从 1 发号，窗口和其他 v2 事件共用序列，首个窗口提交带完整基线，后续差分可以接上。历史消息沿用稳定 ID，新输入使用新 ID。另一主体的 epoch 和序号保持连续。 |
| 调度器收到完成、待交互或失败结果，生成器收尾抛出普通异常 | 收尾期间任务仍为执行中，终态输出在收尾后发送。记录收尾异常，保留对应任务状态并发布原事件。 |
| 同时注册本地轨迹消费者与 OTel exporter | 普通差分、恢复基线和压缩后的窗口提交均到达本地消费者。配置构建或注入的 exporter 均过滤窗口提交，模型、工具和独立压缩 span 照常导出。 |

## 7. Core 实施记录

工作区已接入令牌校验、主体级 epoch 和本地窗口释放。调度器在消费任务的同一异步上下文关闭执行器生成器。收尾期间任务保持执行中，避免其他任务并发裁剪本任务记录。收尾完成后写入终态输出并发布事件。普通收尾异常记入日志，保留执行器已经给出的业务结果。[调度器收尾](../../../../../openjiuwen/core/controller/modules/task_scheduler.py#L468)旧收尾和旧回调携带原执行令牌，令牌失配时跳过窗口变更。Core 只在 exporter 分流后过滤 `context.window.commit`，本地轨迹处理器继续接收。

基线 `5aedfa263` 上的工作区通过 874 项定向单元回归，1 项跳过。覆盖直接 ReAct、控制器、单 Agent 交互超时、原生 Team 的连续 follow-up 及结束释放、三方成员的 IDLE 和停止、旧令牌晚到，以及配置和注入 exporter 的分流。

`fix_dev_bug` 基线 `eabf25530` 的工作区在 Windows / Python 3.11.9 下通过 959 项定向单元回归，1 项跳过。新增调度器用例覆盖完成、待交互和失败三种结果，验证生成器收尾异常时原输出和事件仍只发送一次，原状态正确保留。此前回归一度出现流式耗时断言失败，该用例随后单独复跑通过，也在本次定向回归中通过。[调度器回归](../../../../../tests/unit_tests/core/controller/test_task_scheduler_race.py#L304)

三方成员 Stop 兼容性的定向回归通过 343 项。新增用例覆盖 provider 停止抛错、等待 provider 时取消和等待事件泵时取消。三种情况下沿用原有成员收尾并保留轨迹窗口。确认 adapter 停止并完成原有收尾后，才按原令牌结束轨迹执行。 [Stop 兼容性回归](../../../../../tests/unit_tests/agent_teams/external/test_member_runtime.py#L847)

本次取消按 `external_user` 标记保留整窗后，使用本地联调环境在 Windows 运行 73 项定向测试，全部通过。回归确认三方成员进入 IDLE 时保留窗口，recorder 关闭后、原有 teardown hook 执行时窗口仍可读，Stop 成功返回后窗口释放。provider 抛错、等待 provider 时取消、等待事件泵时取消，以及旧执行令牌的回归仍通过。

PR !4564 检视回归在 Windows 上通过 1122 项。ReAct 的步骤收尾即使抛出异常也会关闭轨迹作用域。原生 Team 的 Stop 调用方取消后，后台停止继续等待监督任务和运行时收尾，再按终态执行的令牌请求释放。独立执行和交互执行只复用属于当前主体的有效令牌，遇到同一主体已有所有者时保留其窗口。调度器遇到无效轨迹元数据时记录告警，以空执行令牌继续完成业务任务，并在退出时恢复原 MoA 上下文。

CR-3 补齐切换会话时的异常收尾。controller 停止报错时，会话切换继续，后台任务停止旧调度器并等待旧任务退出，再按原令牌释放窗口。回归验证新会话能在旧任务收尾期间启动，以及旧收尾不会清掉同主体的新窗口。CR-1 回归通过默认 TaskTool 执行子代理，确认窗口写入父会话和子代理主体对应的键，并在子代理返回后释放。Windows 定向回归通过 1246 项。

PR !4564 同主体重叠回归覆盖原生 Team 异步工具未退出时续聊、后台结果自动唤醒，以及取消后台任务后空闲回收。前两条路径验证各轮沿用原执行令牌和 epoch，窗口提交正常。最后一个相关任务退出且成员空闲后，窗口释放。Windows 分开运行原生 Team、调度与观测回归（1253 项）和 SwarmFlow 工作流回归（502 项），均通过。两组在同一进程运行时有一项工作树用例因 Git 缺少 GIT_CONFIG_VALUE_0 失败，该用例单独运行也通过。

PR !4564 交互 Stop 关闭新轮次准入后，在 finally 通知原执行结束。即使收尾抛异常，已登记的生产者仍可完成最后的轨迹写入，最后一个生产者退出后释放窗口。TaskLoop 提交时记录轮次的轨迹归属键并核对令牌，执行器消费时复核，拒绝失效或归属不匹配的令牌用于目标主体的窗口写入，业务任务继续执行。Windows 分开运行原生 Team、调度与观测回归（1265 项）和 SwarmFlow 工作流回归（502 项），均通过。

PR !4564 外部成员 Stop 重试区分 provider 停止、事件泵退出和成员自身收尾。等待事件泵时取消，如果 provider 已停止、泵已退出且 recorder 已关闭，直接释放原窗口。provider 停止报错或在等待 provider 时取消，重试 Stop 或 Dispose 可以补齐确认，再释放原令牌。TaskLoop 始终透传显式轨迹归属键，只有收到失效或归属错误的令牌才拒绝目标窗口写入，未提供令牌时沿用原有轨迹准入规则。Windows 相关回归通过 752 项。全量 provider 套件另有 5 项因 Codex SDK 缺失、Windows 路径格式和 Unix 权限位断言失败，原提交同样复现。

PR !4564 同主体认领冲突时返回空令牌并记录告警。当前业务继续执行，目标主体的窗口写入在该轮显式禁用，排队期间即使原所有者退出，也不会把这轮误当成新的独立执行。跨会话保留新令牌时，按原令牌结束被替换的执行，已登记的生产者仍可完成最后的写入，最后一个生产者退出后释放旧窗口。基线 `b3c60be1d` 的工作区在 Windows 上通过 425 项观测、单 Agent 调度和原生 Team 回归。 [认领冲突](../../../../../tests/unit_tests/extensions/observability/test_span_context.py#L313) · [调度回归](../../../../../tests/unit_tests/harness/test_deep_agent_event_executor.py#L590) · [旧窗口释放](../../../../../tests/unit_tests/harness/test_deep_agent_interaction.py#L1277)

尚待验证真实三方 provider 的重建链路、跨仓回放以及企业短会话压测。端到端验收见 JiuwenSwarm 的 `B_20261214_2030_trajectory_window_integration`。
