---
id: F_20261208_1357_browser-tool-ownership
title: 并发浏览器子代理工具所有权隔离
type: F
author: ShowHsiang
modules:
  - openjiuwen/harness/subagents
  - openjiuwen/harness/tools/browser_move/playwright_runtime
files:
  - openjiuwen/harness/subagents/browser_agent.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_jev_integration.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_tool_ownership.py
  - tests/unit_tests/harness/tools/browser_move/test_create_browser_agent.py
designs: []
design_note: 按用户确认的 jiuwenswarm issue 14233 现场分析修复现有所有权与任务清理契约，无独立设计。
path_date: '2026-12-08'
path_topic: browser-tool-ownership
path_date_note: 原稿 .agents/agent-docs/features/F_20261208_1357_browser-tool-ownership.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '13:57'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261208_1357_browser-tool-ownership.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 43035bf365b0f6565d4fecda846e908a90cd0351
  migration_sha256: 49a3fe8246eb3a813ac0fafa2267a8c5c3447fb3904d94976b70e5da796ae767
- migration_source: .agents/agent-docs/features/F_20261208_1357_browser-tool-ownership.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 43035bf365b0f6565d4fecda846e908a90cd0351
  migration_sha256: 49a3fe8246eb3a813ac0fafa2267a8c5c3447fb3904d94976b70e5da796ae767
migration_source: .agents/agent-docs/features/F_20261208_1357_browser-tool-ownership.md
migration_revision: 487ba93977ef912a238b2eb166dc93c762e8f809
migration_blob: 43035bf365b0f6565d4fecda846e908a90cd0351
migration_sha256: 49a3fe8246eb3a813ac0fafa2267a8c5c3447fb3904d94976b70e5da796ae767
---

# 并发浏览器子代理工具所有权隔离

## 依据与根因

- SDK 问题：[agent-core #3486](https://github.com/openJiuwen-ai/agent-core/issues/3486)。
- 下游现场：[jiuwenswarm #14233](https://github.com/openJiuwen-ai/jiuwenswarm/issues/14233)。
- 当前契约：[S_18 子代理生命周期](../specs/harness/S_18_subagents-and-lifecycle.md)。
- 现场两个团队成员有不同 MCP/page 身份，却将辅助工具注册为同一 AgentCard owner。
  后注册的 B 覆盖 A 的 reader/batch；B 完成并清理后，A 调用这些工具又启动 B 的连接。
  A 最后只清理自身。尾部 heartbeat 没有成员身份，不能逐条认定来自 B；
  独立使用真实工厂、注册表、Session、派发及 service 生命周期的受控复现确认了 B 被重启后残留 heartbeat。
  现场使用 LLM 模式，不是 Jev 决策错误。

## 实施与取舍

复用 `DeepAgentConfig.tool_owner_id`、AbilityManager 和现有任务 prepare/cleanup：

1. 工厂默认分配实例唯一 owner，保持稳定 AgentCard/checkpoint；显式 owner 不覆盖。
2. 同一浏览器上的任务通过现有执行队列依次取得使用权。当前任务退出时释放自己的 policy 和 MCP 绑定，随后下一任务才能执行。
3. 已进入 prepare 的任务共同持有本实例的辅助工具注册。最后一个使用者退出后按对象身份删除注册。再次 prepare 时只恢复本实例仍持有卡片的工具。

不修改全局 Runner、页面绑定、Cookie、Jev/LLM 策略，不引入新管理器。
不把固定 AgentCard 改成随机 ID，以免破坏 checkpoint 身份；不靠前端强制停止 busy 掩盖连接泄漏。
本修复补充现有生命周期，不替换既有浏览器共享/互斥契约。

## 验证

2026-12-08，Windows，本地既有 Python 环境，未调用模型或外部网页：

- 最新 develop 合并基线 `290a2193e`：factory、runtime tools、service registry、service 及新增 ownership 共 **87 项通过**。
- 当前 jiuwenswarm release 实际 SDK pin `405f42082`：同一补丁、同一组 **87 项通过**。
- 新用例通过真实工厂、全局注册表、AbilityManager 派发、任务生命周期及 service heartbeat；仅外部 MCP/page I/O 替换为桩。
  覆盖 B 正常结束/取消后 A 继续 reader 与 batch、B 不被重启、清理后无 heartbeat/辅助工具、同实例重用、重建及显式 owner。
- 将工厂替换为修复前版本，同一并发用例两种路径均因 A/B 工具 ID 相同失败；恢复补丁后通过。

命令：`python -m pytest tests/unit_tests/harness/tools/browser_move/{test_browser_tool_ownership,test_create_browser_agent,test_browser_runtime_tools,test_browser_service_registry,test_service}.py`，实际 PowerShell 调用逐一列出文件。

尚未重跑打包 Electron 的真实网站集群任务；宿主页签状态投影修复与验证在 jiuwenswarm 维护。
该边界需发布验收继续覆盖，不把受控 I/O 回归称为现场端到端验收。

## 同日复查与收缩

上一补丁无条件 `add_ability` 会绕过新版工厂的 event 注册队列，也会在初次 prepare 时重复刷新已有工具。
新增回归在原补丁上复现：事件尚未 flush，prepare 就将 reader 放入 AbilityManager；静态模式重复注册六个 helper。
修正使用现有 AbilityManager card 身份及 Runner 查询，只恢复该实例仍持有且注册已释放的工具。
初次 event 注册继续由既有事件通道完成，显式移除的能力不会因再次 prepare 被恢复；不新建注册队列或管理器。
验证范围包括实际事件总线/handler、注册后派发、cleanup 后重用和原并发隔离回归。
本轮在上述两个基线上分别运行原五个测试文件及 `test_tool_registration_event_mode.py`，各 **98 项通过**。
这修复的是补丁兼容边界，不改变独立 dispatch 复现已证明的工具所有权根因。

## 官方 PR 基线验证

同日从官方 develop `ebc2cc5a6` 整理净修复，排除 fork 的其他历史代码/文档。
同一组 factory/runtime/service/ownership/event-registration 回归 **98 项通过**。
关联 SDK issue #3486；Swarm 消费方需在 SDK 合入后更新其官方 pin，面板投影不能替代 SDK 隔离。

## 同一实例被并发复用

在原 PR 提交 `5966ccdf6` 上，让两个任务复用同一个子代理实例。前一个任务退出后，后一个任务仍能看到 reader 卡片，但实际派发时报 `Tool instance not found in resource_mgr`，MCP 连接也已被关闭。独立实例的 owner 隔离未覆盖这种用法。

外层任务现在各自申请已有的浏览器执行权。invoke rail 复用外层申请，同一任务的异步收尾也能识别其所有权。等待者被取消时只退出自己的等待，已经交接执行权后再次到达的旧清理也不能释放新任务的资源。回归覆盖延迟清理期间排队、取消同实例或独立实例的等待者、实际 reader/batch 派发及最后一个任务退出后的资源释放。

CI 报告中的三个失败均来自同一项工厂测试对钩子数量的断言。该测试现通过真实工厂分别验证 `llm`、`shadow` 和 `hybrid` 的策略连接、invoke rail 对外层执行权的复用，以及策略客户端只关闭一次。

在官方 develop 基线 `ea44cc800` 上运行整个浏览器模块、事件注册及 TaskTool、SessionSpawnExecutor、SubagentInstance 测试，**1,712 项通过，0 项跳过**。页面用例使用本机无头 Edge 和本地页面。
