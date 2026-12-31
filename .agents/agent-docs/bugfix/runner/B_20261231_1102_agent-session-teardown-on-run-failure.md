---
id: B_20261231_1102_agent-session-teardown-on-run-failure
title: Runner 在智能体执行失败或流提前关闭时未执行会话收尾
type: B
author: litu
author_email: lijinghang2@huawei.com
modules:
  - runner
files:
  - openjiuwen/core/runner/runner.py
  - tests/unit_tests/core/runner/test_runner_agent_session_teardown.py
designs: []
design_note: 恢复 Runner 管理的 AgentSession 在异常路径上既有的 post_run 收尾契约，不改变公开接口或数据格式。
---

# Runner 在智能体执行失败或流提前关闭时未执行会话收尾

GitCode Issue #3013。PR #4960 替代已关闭的 #4895；复查 develop 后确认 #4901 只调整了 `pre_run` 所在的分支，没有覆盖 `post_run` 的遗漏。

## 现象与影响

`Runner.run_agent` 与 `Runner.run_agent_streaming` 对非远程、非 `LegacyBaseAgent` 的智能体由 Runner 管理会话：先 `await agent_session.pre_run(inputs=inputs)`，再执行智能体，最后 `await agent_session.post_run()`。修复前 `post_run()` 只是顺序写在执行语句之后：

```python
await agent_session.pre_run(inputs=inputs)
res = await agent_instance.invoke(inputs, agent_session)
await agent_session.post_run()
```

流式路径在 `async for chunk in agent_instance.stream(...): yield chunk` 循环结束后才调用 `post_run()`。

- `invoke` 抛错时同步路径的 `post_run()` 不执行。
- `stream` 抛错时流式路径的 `post_run()` 不执行。
- 消费方在收到部分分片后 `aclose()` 流时，`GeneratorExit` 从 `yield` 处退出，`post_run()` 同样不执行。
- 公开入口 `Runner.run_agent_streaming` 只把 `GLOBAL_RUNNER.run_agent_streaming(...)` 的分片原样转发，消费方提前关闭外层生成器后，内层生成器依赖垃圾回收时的异步终结，收尾时机不确定。

`AgentSession.post_run()` 负责发送流结束帧并注销 `<session_id>write_stream` 订阅（`_close_stream_on_post_run` 为真时走 `close_stream()`），再调用 `commit()` 经 `checkpointer.post_agent_execute` 持久化执行后的状态，并置 `_post_run_done`。跳过它以后，会话停在已 `pre_run`、未 `post_run` 的中间态：执行后的断点没有提交，流消费方等不到结束帧，写流订阅也没有释放。

## 关联设计与当前契约

本修复没有独立设计文档（`designs: []`）。依据是 `AgentSession.pre_run` / `post_run` 的现有生命周期契约：Runner 管理的会话在 `pre_run` 成功后，无论智能体执行成功、抛错还是消费方提前关闭流，都要执行一次 `post_run` 收尾。修复只让异常路径遵守这一既有契约，不新增接口、配置或数据格式。

远程智能体与 `LegacyBaseAgent` 分支不在此契约内：前者不经过 `AgentSession`，后者由 ControllerAgent 自行管理会话生命周期，本次均未改动。

## 根因与修复决策

根因是成对的 `pre_run` / `post_run` 没有用 `try/finally` 绑定：`post_run` 位于执行语句之后的正常顺序控制流里，执行抛错或生成器被提前关闭都会绕过它。

- `run_agent`：`pre_run` 之后改为 `try/except/else`。正常返回走 `else`，`post_run` 失败照常上抛；`invoke` 抛出任何 `BaseException` 时先在异常路径调用 `post_run` 再原样重抛，收尾自身失败只记 `logger.exception("cleanup after invoke failed")`。
- `run_agent_streaming`：用 `stream_done` 标记区分结束原因，只有 `async for` 完整跑完才在正常路径置真。`finally` 中正常结束直接 `await post_run()`，收尾失败上抛，避免把未落盘结果当成功返回；抛错或被消费方提前关闭时走异常路径，`post_run` 失败只记 `logger.exception("cleanup after stream failed")`。
- 公开入口 `Runner.run_agent_streaming`：先持有内层生成器，`try: async for ...: yield chunk`，`finally: await inner.aclose()`。消费方 `aclose()` 外层流时立即关闭内层生成器并触发它的 `finally` 收尾，不再依赖异步生成器终结器的调度时机。

未采用在单一 `try/finally` 里直接 `await post_run()` 的写法：智能体执行失败后若收尾再失败（例如断点提交抛 `OSError`），新的异常会顶替原始执行异常，调用方看不到真正的失败原因。因此只有正常完成路径让收尾异常上抛，异常路径保留原始异常并把收尾失败记入日志。也没有只修同步入口：流式入口的抛错与提前关闭是同一缺陷的另一条触发路径，且公开入口不显式关闭内层生成器时提前关闭场景的收尾时机不可控。

## 回归证据与适用范围

代码候选为 PR #4960 的提交 `ce148dbed`（分支 `fix/run-agent-post-run-finally`，基于 develop `001947de1`）；本记录与测试注释的随后更新不改动代码。PR 流水线在该代码提交上为 `ci-successful`。

本地环境为 Windows 11、Python 3.12.14 虚拟环境。用例通过 `Runner.run_agent` 与 `Runner.run_agent_streaming` 两个公开入口进入 `GLOBAL_RUNNER`，只替换 `_prepare_agent` 返回的智能体与会话桩，不调用真实模型或数据库：

| 用例 | 场景 | 观察结果 |
|---|---|---|
| `test_run_agent_post_runs_when_invoke_raises` | `invoke` 抛 `RuntimeError` | 原始异常上抛，`post_run` 调用 1 次 |
| `test_run_agent_post_run_failure_keeps_original_error` | `invoke` 抛错且 `post_run` 抛 `OSError` | 上抛的仍是 `RuntimeError`，`post_run` 调用 1 次 |
| `test_run_agent_post_runs_after_stream_raises` | `stream` 迭代时抛 `RuntimeError` | 原始异常上抛，`post_run` 调用 1 次 |
| `test_stream_close_runs_post_run_once` | 取到首个分片后 `aclose()` 流 | 关闭返回时 `post_run` 已调用 1 次 |
| `test_stream_success_propagates_post_run_failure` | 流正常消费完且 `post_run` 抛 `OSError` | `OSError` 上抛，`post_run` 调用 1 次 |
| `test_stream_error_keeps_original_error` | 流抛 `RuntimeError` 且 `post_run` 抛 `OSError` | 上抛的仍是 `RuntimeError`，`post_run` 调用 1 次 |

执行 `pytest tests/unit_tests/core/runner/test_runner_agent_session_teardown.py tests/unit_tests/core/runner/test_runner_session_lifecycle.py -q` 为 10 passed（含既有的会话生命周期用例）。把 `runner.py` 换回修复前版本 `001947de1` 再跑新用例为 5 failed / 1 passed：只有正常流式完成时上抛收尾异常的用例在修复前本就通过，其余 5 条均复现收尾缺失。

适用范围限 Runner 管理的上述两条入口。未验证真实 Checkpointer、真实模型与外部流消费框架的端到端表现；`invoke` 被取消（`CancelledError`）按 `except BaseException` 走同一收尾分支，但没有单独的取消用例。测试只断言 `post_run` 的调用次数与异常类型，不断言真实会话内部的断点内容或结束帧字节。

## 防错模式与资料同步

可复用的模式：成对的生命周期钩子由 `finally` 保证配对；异常路径上的收尾失败只记日志、不覆盖原始异常，正常路径上的收尾失败必须上抛。本次仅把模式记在本记录，未修改模块 AGENTS 或新增 spec，这属于 Runner 的局部生命周期遗漏，尚不需要提升为全仓规则。

资料同步：新增本记录并通过 `sync_documents.py --document` 更新 `.agents/agent-docs/` 下的索引。PR 测试文件模块注释原先引用的 `C-RN-03` 在本仓没有对应文档，已改为引用本记录 id。

## 遗留与后续

无。生产环境如出现收尾失败，可在日志中按 `cleanup after invoke failed` 与 `cleanup after stream failed` 检索，原始执行异常仍由调用方收到。
