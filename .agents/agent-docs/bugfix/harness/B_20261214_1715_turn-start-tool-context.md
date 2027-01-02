---
id: B_20261214_1715_turn-start-tool-context
title: turn.start 中的工具直调遗漏本轮 RunContext
type: B
author: zhangyaomaggie
author_email: zhangyao128@huawei.com
modules:
  - openjiuwen/harness
  - openjiuwen/core/events
files:
  - openjiuwen/harness/deep_agent.py
  - openjiuwen/core/events/builtins/handler_ops/tool_ops.py
  - tests/unit_tests/core/events/test_agent_loop_harness_e2e.py
designs: []
design_note: 修复已有 Ops 执行入口的上下文传递，沿用 Events S_01 第 8 节的权限检查契约。
---

# turn.start 中的工具直调遗漏本轮 RunContext

## 现象与根因

扩展在 `turn.start` 里直接等待 `ops.tool.call()`。报告中的 bash 探针在 default 下成功，
在 automatic 下被 Swarm 的 RootContextRail 以 `root_context_missing` 拦截。
Ops 能定位到真实会话和 Agent，但构造的工具回调只携带身份信息。
AbilityManager 复制回调的 extra 时未得到本轮 run_context，导致工具执行前缺少审批依据。

## 修复与边界

DeepAgent 在派发 turn.start 期间绑定当前调用，退出时恢复。工具真正进入 AbilityManager 前，
仅在同一任务、同一 Session 实例和同一 DeepAgent 实例下复制本轮上下文。
每次调用使用独立副本。子任务继承的 ContextVar 不授予它使用父任务上下文的权限。
显式 ops.tool.check 与工具执行共用构造入口，因此只在执行分支接入。沿用宿主权限检查。

## 验证

Windows、Python 3.11，使用模拟模型和进程内 probe_echo。新增测试
`test_turn_start_ops_tool_call_scopes_run_context_to_direct_calls` 在修改前观测到四次上下文均为空。
修改后两次直接调用取得独立的原始请求数据，子任务与 turn.complete 未继承。
定向运行 test_agent_loop_harness_e2e、test_tool_ops、test_turn_events、test_event_handler_ops
和 test_deep_agent_interaction，103 项通过。

另在 Python 3.13 下加载本地 Swarm RootContextRail，合法请求执行一次并返回探针文本，
缺失与跨会话请求均执行零次，分别返回 root_context_missing 和 root_context_session_mismatch。
此验证未覆盖安装 ZIP、真实 bash、完整智能审批或人工审批恢复。
