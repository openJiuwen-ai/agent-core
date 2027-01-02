---
id: B_20261211_2017_model-stream-cancellation-race
title: 模型流读取在 chunk 就绪与外部取消重叠时丢失取消
type: B
author: zhanglongmin
author_email: zhanglongmin@huawei.com
modules:
- openjiuwen/core/foundation/llm
files:
- openjiuwen/core/foundation/llm/model.py
- openjiuwen/core/foundation/llm/call_scope.py
- tests/unit_tests/core/foundation/llm/test_model_stream_timeout.py
designs: []
design_note: 修复现有模型流的外部取消传播，沿用首个输出和空闲超时预算。
---

# 模型流读取丢失取消导致 Team 暂停等待

## 现象与影响

在 Windows、CPython 3.11.9、本地 Web 的 Code + 集群模式下，Leader 派工后仍有成员在读取模型输出。点击暂停后，Leader 的清理可阻塞在第一个未退出的成员。Core 的 `await exec_task` 在此路径上没有设置等待上限。

**JiuwenSwarm 侧复现证据。** JiuwenSwarm 的 `jiuwenswarm/server/runtime/agent_adapter/team_helpers.py` 在处理后续输入时，用 `_TEAM_TEARDOWN_WAIT_TIMEOUT_SEC` 限制等待上一轮收尾的时长。本次复现版本取 60 秒。超时后由 JiuwenSwarm 向页面发送 `Team is finishing a previous round, please try again in a moment`。

现场诊断显示，同一执行任务在 `wait_for()` 读取 chunk 期间收到取消，计数从 0 增到 1，但仍正常返回了 chunk，调度器随后继续等待任务退出。另一次复现中，成员收完原模型响应后又发起了新调用。

## 根因与修复

成员清理调用链为 `NativeHarness._hard_cancel_round()` → `TaskScheduler.cancel_task()` → `exec_task.cancel()` → `await exec_task`。实际工作由 `TaskLoopEventExecutor` 调用 ReAct，再进入 `Model.stream()`。当流读取使用首个输出或空闲预算时，旧实现用 `asyncio.wait_for()` 包住每次 `stream_iterator.__anext__()`。

CPython 3.11 的 `wait_for()` 在等待方收到 `CancelledError` 且所等的 Future 已完成时，可以直接返回 `fut.result()`。该分支可解释现场记录的取消计数增加与 chunk 正常返回。本机受控实验通过在同一轮事件循环内让 chunk 就绪并取消等待方，复现了这个结果。现场日志记录的是调用边界上的返回和计数，未对 CPython 的 `fut.done()` 分支直接打点。

修复将有预算的 chunk 读取放在 `asyncio.timeout(remaining)` 内，由当前任务直接等待迭代器。预算已用完时直接进入已有超时处理。首个输出和空闲预算计算、超时错误上报及调用标识的绑定逻辑沿用原实现。模型流传播外部取消后，调度器可结束对执行任务的等待，Harness 可发送 stop ack，Leader 可继续清理剩余成员。

同类机制也见 [PersonalContext 容量维护取消记录](../harness/B_20261210_1429_capacity-worker-cancellation.md)。两处分别覆盖模型流读取和容量维护 IPC，各自有独立的回归证据。

## 回归证据

- Core 本地基线 `c25cffa47`。新用例 `test_model_stream_propagates_cancel_when_chunk_is_ready` 在旧实现上失败，修复后验证调用方收到 `CancelledError`、就绪的 chunk 没有交付、没有开始下一次读取。
- 使用模拟 HTTP 响应验证修复后的 OpenAI 兼容 SDK 路径。覆盖等首帧时取消、等后续帧时取消、后续帧就绪与取消同轮发生，三者均传播取消并关闭响应。
- 删除临时诊断日志后，以 Windows / Python 3.11.9 运行模型流超时、调用作用域、ReAct 取消、Team 暂停和 Harness 中止测试，76 项通过。扩展测试中的 Anthropic watchdog 计时断言在修改前也复现过同类失败。
- 在本地 Web 的 Code + 集群模式复测三次，等待成员执行后点击暂停，三次均记录 `runner_paused=True`。其中一轮三名成员均在模型调用中，取消后全部退出，约 4.6 秒完成暂停。

## 范围

运行时保留已有暂停完成、成员取消和超时日志。故障排查期间的 `[TeamPause]` 日志和协程栈采样已清除。本记录的验证范围为本地源码环境，旧 Windows APP 安装包没有重新构建。本轮另观察到成员恢复后旧看板任务可能仍为 `in_progress`，该续跑问题有独立链路。
