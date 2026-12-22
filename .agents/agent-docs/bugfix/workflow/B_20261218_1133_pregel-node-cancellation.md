---
id: B_20261218_1133_pregel-node-cancellation
title: Pregel节点取消后并行任务继续运行且无法恢复
type: B
author: yangchunwanwusheng
author_email: wangshuo66_0630@qq.com
modules: [workflow]
files:
  - openjiuwen/core/graph/pregel/task.py
  - openjiuwen/core/graph/pregel/engine.py
  - openjiuwen/core/graph/graph.py
  - tests/unit_tests/core/graph/test_task.py
  - tests/unit_tests/core/graph/test_pregel.py
designs: []
design_note: 沿用图执行器的失败收尾与检查点恢复机制，区分节点取消和调用方取消整张图。
---

# Pregel节点取消后并行任务继续运行且无法恢复

## 现象与根因

[Issue #2822](https://atomgit.com/openJiuwen/agent-core/issues/2822)中，节点以`CancelledError`结束后，`asyncio.wait(..., return_when=FIRST_EXCEPTION)`仍会等待其他节点。慢节点可能继续写入，也可能一直阻塞。读取已取消任务的异常时会抛出`CancelledError`，它绕过了原来只处理`Exception`的保存路径。

## 修复与边界

任务池在任一节点取消、抛出普通异常或全部节点完成时唤醒。收集已完成的消息，取消并等待其余任务退出，再传播异常。同时发生的普通错误优先，作为返回值交给任务池的`GraphInterrupt`仍等待同批节点完成。

节点取消时保存待重试节点与已完成节点的消息，保存失败时记录错误并继续传播原取消。调用方取消整张图时仍然清理运行中的任务，不因此为首次执行创建快照。取消依赖协程响应，已经发生的外部写入不会自动回滚。

## 验证

Windows 11、CPython 3.11.14，基线dede827a。用`Workflow.invoke`运行三个并行分支，原版慢分支完成了一次模拟写入，未生成检查点。修复后取消阶段没有写入。重建工作流并以同一会话传入`InteractiveInput()`，仅重试取消节点和慢节点，已完成分支只运行一次，最终写入一次并清除检查点。

在12da6adb上应用修复，运行`python -m pytest -o addopts="" -q -ra tests/unit_tests/core/graph tests/unit_tests/core/session/checkpointer tests/unit_tests/core/workflow/test_workflow_with_interrupt.py`，185项通过。新增用例检查取消后的恢复、外部取消、保存失败和并发错误优先级。另以内存图存储及使用内存KV后端的持久化图存储各复验10次。未运行全仓系统测试，未验证外部存储或跨进程重启。
