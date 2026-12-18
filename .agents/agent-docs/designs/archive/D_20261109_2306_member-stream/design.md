---
id: D-20261109-2306-member-stream
type: D
title: Team 成员流与诊断日志
slug: member-stream
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-09'
updated: '2026-11-09'
archived-date: '2026-11-09'
domain: core
modules:
- agent-teams
tags: [team-stream, member-attribution, diagnostics]
scope: Agent Teams 成员流的来源标注、Leader 汇流与可选诊断日志
related:
- D-20261109-2248-runtime-lifecycle
- SDD-0022
files: []
path_topic: member-stream
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team 成员流与诊断日志

## 1. 设计定位与阅读说明

Team 的 Leader、成员和框架标记共用面向调用方的一条流。调用方需要辨认每块内容的来源，排查问题时也需要把交错的 token 还原为可阅读的诊断记录。本文按当前代码整理这条链路。成员输出是公开流契约，诊断文件由宿主按需启用。

## 2. 背景、目标与范围

成员并发产出模型内容时，Leader 流按实际到达顺序传递数据。来源随 chunk 传递，日志器可以复用同一份来源信息，独立维护每个成员的聚合状态。这样既能即时呈现团队输出，也能在需要时把同一来源的连续 token 写成一条记录。

范围覆盖来源字段、本进程成员转发和 Leader 流上的诊断日志。空闲与完成信号的产生条件见[《Team 空闲、完成与自动暂停》](../D_20261109_2248_runtime-lifecycle/design.md#54-团队空闲完成与自动暂停)，会话恢复与运行收尾见[《Team 运行会话与生命周期》](../D_20261109_2248_runtime-lifecycle/design.md)。OTel span 采集与导出由[轨迹采集 D](../../proposals/D_20260915_trajectory-observability-framework/design.md)维护。

## 3. 设计约束、假设与待决问题

- 成员身份来自 Team Agent 蓝图，既有 chunk 结构沿用核心 `OutputSchema`。公开成员流约定见[成员与流式输出 S](../../../specs/agent_teams/S_05_member-spawn-and-stream.md)，诊断日志约定见[监控与可观测性 S](../../../specs/agent_teams/S_14_monitor-and-observability.md)。
- 转发观察者要求 Leader 与成员的 Agent 实例在同一进程可引用。宿主拥有诊断路径和启用条件，Runner 只消费宿主提供的日志器。
- 模块关系见 [Agent Teams 概览](../../../architecture/agent-teams/overview.md)和[架构](../../../architecture/agent-teams/architecture.md)。现行范围内无额外待决接口。

## 4. 总体方案与设计取舍

| 环节 | 责任 | 可观察行为 |
| --- | --- | --- |
| 成员运行时 → `StreamController` | 按蓝图标记 `source_member` 和 `role`，先送本地队列，再通知已登记的观察者。 | 单条输出携带来源，本地流有自己的结束边界。 |
| `SpawnManager` → Leader 队列 | 对持有成员 Agent 引用的句柄登记观察者，将已标注的 chunk 转发给 Leader。 | 成员内容与 Leader 内容汇流，来源随输出保留。 |
| Runner → 调用方与日志器 | Leader 流直接供调用方消费，已注入的 `TeamStreamLogger` 同时接收 ready 标记和后续 chunk，结束时刷写并关闭。 | 文件按成员与角色汇总诊断内容，调用方仍获得原流的 chunk。 |

- **标注放在 Team 层。** `TeamOutputSchema` 扩展既有输出结构，单 Agent 路径保持原 schema。进程内观察者复用已经带标签的 chunk，省去消息总线再分发，覆盖范围取决于 Agent 引用和队列是否可用。 [F_02 的取舍](../../../features/agent_teams/F_02_member-attributed-streaming.md#决策)
- **日志器按来源独立维护聚合。** 若只使用一个聚合游标，Leader 与成员交错输出会反复打断彼此的 token 片段。按 `(成员, 角色)` 维护缓冲和去重状态，代价是诊断文件中的聚合记录会在该来源切换内容类型或结束刷写时出现。 [F_09 的取舍](../../../features/agent_teams/F_09_team-stream-logging.md#决策)

## 5. 详细设计

### 5.1 来源标注与进程内转发

`TeamOutputSchema` 保留 `type`、`index`、`payload`，额外携带 `source_member` 和 `role`。成员名可用时，`StreamController` 将普通 `OutputSchema` 包装成带标签的 chunk。已带相同标签的实例直接复用，标签不同则用当前生产者身份复制更新。成员名缺失或对象并非 `OutputSchema` 时原样透传。归属包装保留收到的 payload，模型组名称等业务归一化可在包装之前发生。 [输出类型](../../../../../openjiuwen/agent_teams/schema/stream.py) · [来源标注](../../../../../openjiuwen/agent_teams/agent/stream_controller.py) · [Runner 标记](../../../../../openjiuwen/core/runner/team_runner.py)

本地队列存在时，成员控制器先入队，再逐个等待观察者处理。单个观察者抛出的普通异常会记录日志并解除登记，取消信号继续传播。慢观察者仍可能延迟后续转发。原生进程内成员和以进程内句柄托管的外部 CLI 成员可接入此转发。跨进程成员不走这条观察者路径。Leader 队列尚未建立或已释放时，当前转发 chunk 丢弃。成员清理先解除观察者，再停止句柄。 [控制器](../../../../../openjiuwen/agent_teams/agent/stream_controller.py) · [转发与清理](../../../../../openjiuwen/agent_teams/agent/spawn_manager.py)

`close_stream()` 取消待发的空闲定时器，有队列时直接向当前控制器的队列写入 `None`。结束哨兵不经过观察者，队列消费者读到后结束，调用方和日志器都只收到结束前的 chunk。成员本地结束时 Leader 仍可读取其他来源。会话层可另在 payload 中标注 `source_agent_id` 和 `source_team_id`，`TeamStreamLogger` 的归属来自 `TeamOutputSchema` 字段。 [结束哨兵](../../../../../openjiuwen/agent_teams/agent/stream_controller.py) · [队列消费](../../../../../openjiuwen/agent_teams/agent/team_agent.py) · [会话层输出](../../../../../openjiuwen/core/session/agent_team.py)

框架标记同样可以携带成员与角色字段，语义由 `payload.event_type` 区分。`team.runtime_ready` 在 Runner 激活后、协调流启动前发送，`team.recovered` 由协调内核在启动末尾发送。`team.idle` 保持 Leader 流开放，`team.completed` 在持久团队完成关流时先于 Leader 的 `None` 入队。流式调用可见这些框架标记，非流式 `TeamAgent.invoke()` 跳过其队列中的 `team.*` 框架标记，保留最后一个实际输出。信号触发条件由空闲完成 D 维护。 [Runner](../../../../../openjiuwen/core/runner/team_runner.py) · [协调内核](../../../../../openjiuwen/agent_teams/agent/coordination/kernel.py)

### 5.2 Runner 的可选诊断日志

调用方为一次 Leader 流构造一个 `TeamStreamLogger` 并通过 `stream_logger` 注入。`run_agent_team_streaming` 与 `start_agent_team_streaming` 的 Leader 路径共用该接入。Runner 在 ready 标记和后续 chunk 被交给调用方之前调用 `feed`，并在激活返回后的 `finally` 调用 `flush`。若 spec 解析或 `activate()` 提前抛错，宿主负责关闭已构造的日志器。成员专用流和 `base=True` 路径跳过日志器。jiuwenswarm 的 `_consume_stream_with_query()` 在 `JIUWENSWARM_TEAM_STREAM_TRACE` 启用时构造并注入日志器，也在外层 `finally` 兜底刷写。 [Runner 流入口](../../../../../openjiuwen/core/runner/team_runner.py)

日志器按 `TeamOutputSchema` 类型筛选成员记录，缺失的成员或角色在文件里显示为 `<unknown>`。它按 `(source_member, role)` 独立聚合连续的模型正文或推理 token。同一来源切换类别或到达离散记录时，先刷出该来源的缓冲。该来源本轮已累积非空的 `llm_output` 后，后续 `answer` 跳过，其他来源的 `answer` 仍可作为回退。`team.runtime_ready` 单列为诊断类别，空闲、完成等标记按普通消息处理。工具参数和结果等离散摘要有长度上限，累积的模型正文保持完整。`flush` 刷出各来源的尾段并关闭文件。 [日志聚合](../../../../../openjiuwen/agent_teams/monitor/stream_logger.py)

构造日志器时按追加模式打开目标文件，路径不可用会向构造方报错。`TeamStreamLogger` 直接同步写入宿主指定文件，`feed`、`flush` 及文件写入隔离各自的异常。写入失败时记录可能缺失，写入耗时仍计入当前流的处理路径。聚合记录用于排查输出归属与内容，逐 chunk 的实时顺序由公开流提供。 [文件生命周期与异常处理](../../../../../openjiuwen/agent_teams/monitor/stream_logger.py)

### 5.3 与 OTel 采集的边界

诊断日志消费 Runner 即将交给调用方的 chunk。OTel 侧通过 Team 观测 Rail 补充 span 上下文，并由 `SpanRecordProcessor` 将结束的 span 分发给注册消费者。两条路径各自启用和输出。成员标签用于流归属和诊断聚合，OTel 的会话关联、采集和导出由轨迹采集 D 维护。 [Team 观测 Rail](../../../../../openjiuwen/agent_teams/observability/rail.py) · [Span 记录分发](../../../../../openjiuwen/extensions/observability/span_record_processor.py)

## 6. 影响面与实施设计

| 实施单元 | 责任与依赖 | 验证入口 |
| --- | --- | --- |
| 成员流归属与转发 | Team schema 提供来源字段，控制器与 SpawnManager 维护本地队列、观察者和 Leader 转发。 | V-01、V-02 |
| 可选诊断日志 | Runner 向注入的日志器传递 Leader 流，日志器独立聚合与落盘。 | V-03、V-04 |

沿用现有公开流、调用入口和日志格式。成员流与日志各自的现行契约继续由第 3 节的 S 维护。

## 8. 验证设计与通过条件

| 编号 | 操作与通过条件 | 验证入口 |
| --- | --- | --- |
| V-01 | 让 Leader 与两个成员交错输出，核对归属包装保留传入的 payload，并标记正确的成员、角色。单个观察者抛出异常后应解除登记，生产者本地流仍可消费。 | [控制器用例](../../../../../tests/unit_tests/agent_teams/test_stream_controller.py) |
| V-02 | 在进程内成员结束、Leader 队列缺失及成员清理时核对转发。成员的结束哨兵由成员队列消费，Leader 可继续读其他输出。队列缺失时丢弃转发，清理后观察者已解除。 | [成员转发用例](../../../../../tests/unit_tests/agent_teams/test_spawn_manager_chunk_forward.py) |
| V-03 | 用相同的流序列分别启用和省略日志器，核对调用方可见 chunk 一致。检查文件中按来源聚合和去重、ready 标记及结束刷写。核对 `team.idle`、`team.completed` 作为流消息到达，结束哨兵留在队列内。 | [Runner 流用例](../../../../../tests/unit_tests/agent_teams/test_runner_team_runtime.py) · [日志用例](../../../../../tests/unit_tests/agent_teams/monitor/test_stream_logger.py) |
| V-04 | 注入写入失败、普通 `OutputSchema` 和不可用构造路径。日志写入异常由日志器隔离，普通 chunk 不写成员记录，路径构造错误由调用方接收。另覆盖 `activate()` 抛错时由宿主关闭已构造的日志器。 | [日志异常用例](../../../../../tests/unit_tests/agent_teams/monitor/test_stream_logger.py) |

## 9. 设计风险与已知限制

成员汇流依赖进程内句柄和可用的 Leader 队列。日志按来源缓冲，文件中一条记录的写入时间反映聚合刷写时间。需要按到达顺序处理输出的消费者应直接读取 Leader 流。

## 10. 按日期记录的评审与设计修订

草案按已确认的合建范围整理。

- 2026-11-09，本会话用户确认设计正文，按当前代码已实现的范围归档。实施与历史验证依据见第 11 节。

## 11. 参考与交接

- [F_02 成员归属流式输出](../../../features/agent_teams/F_02_member-attributed-streaming.md)保留来源字段、观察者转发、哨兵和历史验证。
- [F_09 Team 流日志](../../../features/agent_teams/F_09_team-stream-logging.md)保留按来源聚合、可选注入和日志写入异常隔离的实施与验证记录。

- [F_25 Runtime](../../../features/agent_teams/F_25_external-cli-hardening-and-gemini.md#runtimeexternalruntimepy)仅作旧外部 CLI 产出实时 chunk、接入成员流转发的章节背景。现行汇流规则见 §5.1。

后续若调整流标签、转发或日志写入，按第 6 节的责任边界和第 8 节的通过条件核对，实际实施与验证记录归关联 F。
