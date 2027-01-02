---
id: B_20261220_1053_pregel-node-exit
title: Pregel节点异常退出后同批任务未完成清理
type: B
author: yangchunwanwusheng
author_email: wangshuo66_0630@qq.com
modules: [workflow]
files:
  - openjiuwen/core/graph/pregel/task.py
  - tests/unit_tests/core/graph/test_task.py
designs: []
design_note: 补齐任务池已有的失败收尾路径，沿用当前引擎的检查点策略。
---

# Pregel节点异常退出后同批任务未完成清理

## 复现

[!4604的评审](https://atomgit.com/openJiuwen/agent-core/merge_requests/4604)指出，节点抛出不属于`Exception`或`CancelledError`的`BaseException`时，兄弟任务仍可能继续执行。用自定义退出异常和两个事件验证。慢分支就绪后等待放行，另一分支抛出异常。在`Workflow.invoke`向调用方传播异常后放行，原版慢分支仍会写入内存列表。

## 根因与处理

任务池从运行表取出已完成的任务后调用`result()`。未捕获的退出信号会跳过失败登记、后续结果收集和`cancel_all()`。现在记录第一个此类退出信号，收集同批已经完成的消息，取消并等待其余协程退出，再传播原对象。即使同批还有普通错误，也不能让它遮蔽退出信号。普通错误、节点取消与图中断之间的优先级不变。

本次只处理任务池取得的节点结果。没有为这类退出新增检查点，不改变事件循环对`KeyboardInterrupt`或`SystemExit`的处理，也无法回滚外部写入。

## 回归

基线`48c89e7e`，Windows 11、CPython 3.11.14。将异常节点排在成功节点和普通错误节点之前或之后，两项新增测试在基线均失败。修复后检查异常对象身份、失败节点、已完成消息及慢分支的异步清理。上述工作流复验3次，异常返回后仍有模拟写入的次数由3次降至0次。节点取消对照组前后均为0次。

运行`python -m pytest -o addopts="" -q -ra tests/unit_tests/core/graph tests/unit_tests/core/session/checkpointer tests/unit_tests/core/workflow/test_workflow_with_interrupt.py`，198项通过。未运行全仓系统测试。

### 同步develop后的复验

在develop的`a361b22b`上合并本修复后，Windows、CPython 3.11.14下运行`test_task.py`、`test_pregel.py`和`test_compiled_graph_cancel.py`，25项通过。

`b5b81774`的远端单测报告仅有浏览器用例`test_shared_deadline_closes_started_request_and_keeps_source[False]`失败。该用例在请求开始前设定30毫秒的绝对期限，再断言请求已经执行清理。分别在`a361b22b`和`b5b81774`运行原用例，正常调用均通过。在计算剩余时间前模拟50毫秒调度延迟，两者都在进入请求前超时，并在原用例第114行得到相同的空清理列表。去掉延迟后两者再次通过。该对照说明基线可复现相同症状，无法据此确认远端当时的调度时序。未修改浏览器代码或测试。
