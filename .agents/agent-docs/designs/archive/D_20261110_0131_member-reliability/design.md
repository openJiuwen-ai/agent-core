---
id: D-20261110-0131-member-reliability
type: D
title: Team 成员行为异常检测与处置
slug: member-reliability
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-10'
updated: '2026-11-10'
archived-date: '2026-11-10'
domain: core
modules:
- agent-teams
tags: [reliability, member-monitoring, remediation]
scope: Agent Teams 进程内成员行为信号、团队消息往返检测与分级处置
related:
- SDD-0016
files: []
path_topic: member-reliability
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team 成员行为异常检测与处置

## 1. 设计定位与阅读说明

工具连续失败、调用循环和异常长输出会让成员持续消耗执行资源。设计在成员的执行回调处采集信号，按异常级别记录、通知 Leader 或投递本地纠正提示。团队消息往返由 Leader 单独检测，避免将团队级序列混入成员的工具调用窗口。

## 2. 背景、目标与范围

范围涵盖启用与角色选择、成员内检测、团队消息往返、Leader 自监控和分级处置。它复用进程内 DeepAgent 的回调和团队协调通道。只读 Monitor、OTel 导出、进程心跳与恢复各自维护。三方 SDK 的重试进度、最终失败、错误分类与认证回退见[三方 Agent 可靠性 D](../D_20260821_third-party-agent-reliability/design.md)。

## 3. 设计约束、假设与待决问题

- 成员侧 rail 在执行点采集信号，检测器以信号和自己的窗口状态作判断。Leader 侧 handler 按团队策略接收异常并组织处置提示。
- 自动纠正通过本地 steering 提示完成。停成员、取消任务和创建替代成员由 Leader 通过已有工具决策。
- 架构与配置契约见 [Agent Teams 概览](../../../architecture/agent-teams/overview.md)、[架构](../../../architecture/agent-teams/architecture.md)和[可靠性框架 S](../../../specs/agent_teams/S_19_reliability-framework.md)。以下按当前调用路径说明实现边界。

## 4. 总体方案与设计取舍

| 决策 | 方案与依据 |
| --- | --- |
| 统一采集与独立检测 | 一个 `ReliabilityRail` 将工具和模型回调转换为 `Signal`。monitor 扇出到已启用的成员检测器，单个检测器抛错时记录并继续。 |
| 原地自纠与 Leader 决策分离 | 成员可在预算内给自己的执行队列追加提示。通知和升级交给 Leader 处理，避免检测器直接改任务状态。 |
| Leader 本地自监控 | Leader 的异常直接交给本地 handler，绕过协调消息的发送者自过滤。其他受监控成员复用团队事件通道。 |

## 5. 详细设计

### 5.1 启用条件与信号采集

`TeamAgentSpec.reliability.enabled` 默认关闭。启用后，dispatcher 注册 `ReliabilityHandler`。成员装配要求成员名存在且角色在 `monitor_roles` 中，默认角色是 `leader` 和 `teammate`。非 Leader 的成员 rail 还要求可用的 messager，Leader 使用本地 reporter。检测窗口、预算窗口和已绑定的本地 sink 由该成员的内存组件保存，原生运行周期重建时用新 rail 包装同一组组件。 [配置](../../../../../openjiuwen/agent_teams/reliability/config.py) · [成员装配](../../../../../openjiuwen/agent_teams/agent/agent_configurator.py) · [组件生命周期](../../../../../openjiuwen/agent_teams/reliability/factory.py) · [协调处理器装配](../../../../../openjiuwen/agent_teams/agent/coordination/dispatcher.py)

工具和模型回调生成调用、结果、异常、响应长度等信号。工具正常完成时记录结果，异常由 `on_tool_exception` 单独报告。失败或暂停时，`after_tool_call` 不产生成功信号，以免清掉连续错误计数。模型错误采样在调用回调层，输出和思考长度来自模型响应。频繁压缩通过相邻模型调用前的消息数骤降推断。成员检测器由各自的配置开关装配，具体阈值由配置和 S 维护。 [成员信号](../../../../../openjiuwen/agent_teams/reliability/rail.py) · [压缩推断](../../../../../openjiuwen/agent_teams/reliability/detectors/compaction.py)

团队级消息往返检测由 Leader 侧 `ReliabilityHandler` 持有。检测器按发送方和收件方统计同一对成员连续反向发送的消息。默认从第一条起数，达到 6 条时报告 MEDIUM，达到 12 条时报告 HIGH。第三方参与或方向未反转时，当前定向消息开启新的计数。handler 为 MESSAGE 和 BROADCAST 注册回调，实际仅接受 `MessageEvent` 载荷，普通 `BroadcastEvent` 不参与计数。当前团队级工厂读取 `min_volleys` 并创建检测器，`pingpong.enabled` 未接入这一装配分支。 [团队异常处理](../../../../../openjiuwen/agent_teams/reliability/handler.py) · [往返检测](../../../../../openjiuwen/agent_teams/reliability/detectors/pingpong.py) · [事件类型](../../../../../openjiuwen/agent_teams/schema/events.py)

### 5.2 分级处置与本地预算

| 默认级别 | 成员侧本地动作 | 上报路径 |
| --- | --- | --- |
| LOW | 无 | 观察日志 |
| MEDIUM | 无 | 向 Leader 提交报告提示 |
| HIGH | 在预算内追加纠正 steering | 向 Leader 提交报告提示 |
| CRITICAL | 在预算内追加纠正 steering | 向 Leader 提交用户升级提示 |

monitor 按策略路由并返回异常，rail 再尝试本地自纠。团队级往返异常直接进入 Leader 的提示路由，无成员 rail 自纠步骤。Leader handler 在配置了用户升级动作时优先投递升级提示，否则按配置投递报告提示。用户是否及如何被告知由后续 Leader 回合处理。 [默认分级](../../../../../openjiuwen/agent_teams/reliability/remediation/policy.py) · [成员异常路由](../../../../../openjiuwen/agent_teams/reliability/monitor.py) · [Leader 提示路由](../../../../../openjiuwen/agent_teams/reliability/handler.py)

`LocalAutoRemediator` 仅对策略允许 `LOCAL_STEER` 的适用异常尝试生成纠正文本。默认滑动窗口为 60 秒，最多允许 5 次。本次合资格尝试先计入窗口，超过预算时跳过本地提示，已有上报按原策略处理。`MODEL_UNAVAILABLE` 和 `MODEL_ROUTE_NOTICE` 在预算计算前跳过本地自纠。模型组切换通知的历史依据见第 11 节。这个预算限制纠正提示的产生频率，进入队列后的批次消费由现有 steering 路径负责。 [自纠预算](../../../../../openjiuwen/agent_teams/reliability/remediation/local.py) · [入队入口](../../../../../openjiuwen/agent_teams/reliability/rail.py)

### 5.3 Leader 自监控与结果感知

非 Leader 成员用 `EventAnomalyReporter` 发布 `AnomalyDetectedEvent`，由 Leader 的 handler 消费。Leader 使用 `LocalAnomalyReporter`。dispatcher 就绪后，`TeamAgent` 将 `handle_local_anomaly` 绑定到 rail 的本地 sink。未绑定时本地 reporter 记录警告并跳过这次报告。团队事件发布失败记录日志。 [两类 reporter](../../../../../openjiuwen/agent_teams/reliability/reporter.py) · [本地绑定](../../../../../openjiuwen/agent_teams/agent/team_agent.py)

`RepeatToolCallDetector` 在调用前按工具名与参数计算调用键。正常完成用 `stable_result_hash(tool_result)` 记录结果，异常用错误文本记录 outcome。默认窗口保留 30 次调用。连续 20 次相同的调用键和 outcome 为 HIGH，达到 30 次为 CRITICAL。两个不同调用键带各自稳定 outcome 交替达到 10 次为 MEDIUM。窗口内同一调用键累计达到 10 次触发 LOW 普通重复告警，结果是否相同不影响这项计数。检测器从命中的规则中选择最高级别，只有级别上升时才再发告警。达到阈值后由第 5.2 节的策略决定处置。 [循环判断](../../../../../openjiuwen/agent_teams/reliability/detectors/repeat_tool.py) · [稳定哈希](../../../../../openjiuwen/agent_teams/reliability/window.py)

### 5.4 与三方 SDK 可靠性的接缝

三方 SDK 重试进度由 `ExternalRuntimeHandler` 消费。该 handler 独立注册，最终失败通过团队邮箱和 `MessageHandler` 投递。两条 SDK 路径不走成员行为异常的 `ReliabilityHandler` 分级流程。 [三方 SDK 的投递边界](../D_20260821_third-party-agent-reliability/design.md) · [dispatcher 装配](../../../../../openjiuwen/agent_teams/agent/coordination/dispatcher.py)

## 6. 影响面与实施设计

| 实施单元 | 责任 | 验证入口 |
| --- | --- | --- |
| 可选装配与采集 | 装配层筛选角色，成员 rail 发出工具与模型信号，Leader 接收可用团队事件。 | V-01、V-02 |
| 上报与分级动作 | monitor、reporter、handler 按角色与策略分工，本地自纠受窗口预算限制。 | V-02、V-03 |
| Leader 自监控与结果感知 | 本地 sink 完成 Leader 自报，调用键与结果区分重复和稳定循环。 | V-04、V-05 |

## 7. 兼容与迁移

F_29 中仅默认监控 Teammate 的描述保留为初版行为，F_30 引入 Leader 本地自报后，当前默认角色包含两者。F_29 的信号、处置与验证记录按历史实施阶段阅读。

## 8. 验证设计与通过条件

| 编号 | 操作与通过条件 | 验证入口 |
| --- | --- | --- |
| V-01 | 检查关闭与开启时的装配。触发工具成功、失败、暂停和模型调用异常，核对信号、暂停时无工具结果以及检测输出。 | [集成用例](../../../../../tests/unit_tests/agent_teams/reliability/test_integration.py) · [rail 生命周期用例](../../../../../tests/unit_tests/agent_teams/reliability/test_rail_lifecycle.py) |
| V-02 | 从非 Leader 上报异常，并向 Leader 送入连续反向的定向消息。核对角色门、载荷过滤、往返阈值与报告路由。 | [handler 用例](../../../../../tests/unit_tests/agent_teams/reliability/test_handler.py) · [往返用例](../../../../../tests/unit_tests/agent_teams/reliability/test_pingpong.py) |
| V-03 | 验证不同严重度和预算内外的处置。超过本地预算时无纠正提示，适用的上报或升级提示仍走 Leader 路径。 | [处置用例](../../../../../tests/unit_tests/agent_teams/reliability/test_remediation.py) · [rail 用例](../../../../../tests/unit_tests/agent_teams/reliability/test_rail.py) |
| V-04 | 对比 Leader sink 绑定前后，核对本地异常是否进入同一策略路由，以及非 Leader 的事件上报。 | [reporter 用例](../../../../../tests/unit_tests/agent_teams/reliability/test_reporter.py) · [集成用例](../../../../../tests/unit_tests/agent_teams/reliability/test_integration.py) |
| V-05 | 对相同调用分别重复相同结果和不同结果，再验证稳定交替和异常 outcome。核对循环告警和普通重复计数的边界。 | [检测器用例](../../../../../tests/unit_tests/agent_teams/reliability/test_detectors.py) · [哈希用例](../../../../../tests/unit_tests/agent_teams/reliability/test_window.py) |

## 9. 设计风险与已知限制

消息数骤降只是压缩推断。结果中的时间戳或随机标识可能使稳定循环难以识别。检测窗口与本地预算属于成员进程中的组件状态。

## 10. 按日期记录的评审与设计修订

草案按本次确认的补建范围整理。

- 2026-11-10，本会话用户确认设计正文，按当前代码已实现的范围归档。实施与历史验证依据见第 11 节。

## 11. 参考与交接

直接实施记录和历史验证证据

- [F_29 成员可靠性框架](../../../features/agent_teams/F_29_reliability-framework.md)
- [F_30 Leader 自监控与结果感知重复检测](../../../features/agent_teams/F_30_reliability-self-monitor-and-result-aware-repeat.md)

模型组切换通知仅参考 [模型组路由 F 的「决策归属与关系」](../../../feature-impl/F_20261103_0928_model-group-routed-model.md#决策归属与关系)，说明共享 handler 内模型通知的投递时机，保留该 F 的原归属。

后续调整信号、分级、预算或结果判定时，按第 6 节的责任和第 8 节的通过条件验证。实际执行证据留在对应 F。
