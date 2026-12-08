---
id: F_20261208_1357_browser-tool-ownership
title: 并发浏览器子代理工具所有权隔离
type: F
author: ShowHsiang
modules:
  - openjiuwen/harness/subagents
files:
  - openjiuwen/harness/subagents/browser_agent.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_tool_ownership.py
designs: []
design_note: 按用户确认的 jiuwenswarm issue 14233 现场分析修复现有所有权与任务清理契约，无独立设计。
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
2. prepare 仅恢复本实例已注册过且已从 Runner 释放的辅助工具；逆序 cleanup 先停止 policy/runtime，再删除自身辅助工具注册。
3. 删除前检查注册对象身份，避免清理其他实例后来注册的对象；同一实例可以再次 prepare。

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
