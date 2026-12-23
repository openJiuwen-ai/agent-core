---
id: F_20261204_1150_tool-call-timeout
title: 显式工具超时与父子 agent 配置继承
type: F
author: lizhiyuan
author_email: lizhiyuan65@huawei.com
modules:
  - openjiuwen/core/foundation/tool
  - openjiuwen/core/single_agent
  - openjiuwen/harness
files:
  - openjiuwen/core/foundation/tool/base.py
  - openjiuwen/core/foundation/tool/timeout.py
  - openjiuwen/core/single_agent/ability_manager.py
  - openjiuwen/harness/deep_agent.py
  - openjiuwen/harness/tools/subagent/task_tool.py
  - openjiuwen/harness/tools/subagent/subagent_tools.py
  - openjiuwen/harness/subagent_runtime/session_manager.py
designs: []
design_note: 依据用户桌面 design.md 第二部分与本会话确认的增量要求实施；未新建仓内设计文档。
path_date: '2026-12-04'
path_topic: tool-call-timeout
path_date_note: 原稿 .agents/agent-docs/features/F_20261204_1150_tool-call-timeout.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '11:50'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261204_1150_tool-call-timeout.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 1b7422a25e097cd8cca415154f91d10ca05d2f6c
  migration_sha256: e0a65411476218ad1962e7ffdff7fa7edd0010371b45a2fe07f00de2517a327f
- migration_source: .agents/agent-docs/features/F_20261204_1150_tool-call-timeout.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 1b7422a25e097cd8cca415154f91d10ca05d2f6c
  migration_sha256: e0a65411476218ad1962e7ffdff7fa7edd0010371b45a2fe07f00de2517a327f
migration_source: .agents/agent-docs/features/F_20261204_1150_tool-call-timeout.md
migration_revision: 348ea4d2accf5d2122a728b02be9c56cd983904e
migration_blob: 1b7422a25e097cd8cca415154f91d10ca05d2f6c
migration_sha256: e0a65411476218ad1962e7ffdff7fa7edd0010371b45a2fe07f00de2517a327f
---

# 实施与决策

2026-12-04。当前进度与验证由本记录维护；契约见 [工具契约](../specs/harness/S_05_tools-contract.md) 和 [子 agent 运行时](../specs/harness/S_10_subagent-runtime.md)。

| 范围 | 实施 |
| --- | --- |
| 字段 | `call_timeout` 默认 300，有限正数或 None；保留旧 properties 读取，新字段优先。 |
| 注册 | 注册表保留原卡片对象；配置覆盖保存在各 agent 独立的执行策略卡片中。共享原卡片的超时不被覆盖，移除策略后恢复原声明值。 |
| 序列化 | 保留未设置、数值、显式 null 的区别，避免默认值在往返后覆盖旧配置或输入相关预算。 |
| 转发和 MCP | tool_call 按目标完整预算加 10 秒；MCP 沿用现有 10% / 5～60 秒清理余量。 |
| 子 agent | 继承父配置；task_tool 按类型选取 task_timeout_s；常驻实例选取 turn_timeout_s；wait 按本次参数加 10 秒。 |
| 迁移 | 仅将已有特殊声明移入新字段，不增加普通工具的超时时间，不改重试策略。 |

与桌面早期方案的差异：经用户确认，数值从非负改为严格正数，支持 None；MCP 沿用最新基线的动态清理余量，120 秒对应 132 秒外层，不采用旧稿的减 10 秒。对既有子 agent 只更新配置，不调用 configure 重建 rails，回归证明原 rails 保留。

## 验证

- Python 3.11，Windows，当前工作区：定向 pytest 304 通过、4 跳过。覆盖新配置实际取消、None 硬上限、注册和资源回退、MCP 预算传递、渐进式转发、父子继承、常驻实例 TIMEOUT、浏览器预算，以及既有 DeepAgent/Spec/TaskTool 行为。
- 测试入口：新 `test_tool_timeout_configuration.py`、`test_tool_timeout_inheritance.py`，以及原 `test_ability_call_timeout.py`、`test_ability_mcp_deadline_layering.py`、`test_deep_agent.py`、`test_leaf_spec_build.py`、`test_progressive_tool_rail.py`、`test_task_tool.py`、`test_subagent_tools.py`、`test_session_manager.py`、`test_turn_timeout.py`、`test_browser_local_decision_loop.py`、`test_call_tool_timeout_forwarding.py`。
- 补充卡片装饰器、序列化、MCP allowlist、暴露、注册与注销兼容性回归：55 项通过。检视后对 CUA None 预算加上相同硬上限，防止内部恢复结果晚于外层取消；父子继承与 TaskTool 复验 38 项通过（与前组有重叠）。
- 本地 main.py 使用模拟 OpenAI HTTP 流服务跑通真实 DeepAgent.stream，强制一个工具调用，0.05 秒配置约 0.06 秒取消并输出 PASS。模型 URL/key/name 留空；该本地演示不提交。
- 未接真实模型服务或真实 MCP 服务；4 个浏览器用例按原条件跳过。本次不证明全仓测试或实际第三方服务的清理耗时。

用户文档同步：自定义工具指南、中文/英文 MCP 工具指南。无新增环境变量桥接和额外默认配置项。旧功能的其他契约不变。

## 2026-12-07 检视意见处理

| 意见 | 决策与理由 |
| --- | --- |
| 三处类外调用受保护方法 | 增加公开的卡片预算解析与完整调用预算查询接口，浏览器和 CUA 委派改用公开接口。 |
| a：正数子任务预算超过 3600 秒 | 不增加截断。既定语义允许显式正数超过 3600 秒，3600 仅约束 None 豁免；全局绝对上限的旧注释有误，已澄清。新增实际调度回归，分别验证 7200 秒配置和 None 对应 7200 / 3600 秒。 |
| b：预构建子 agent 的空配置 | 修复。读取前检查父、子配置；未 configure 的子实例仍可返回并接收能力管理器策略。父实例未配置时仍在规格查找入口返回原有结构化错误。 |
| c：复制卡片破坏卸载归属 | 修复。注册表保留原对象，执行策略另存；策略更新、移除和重新注册均维护该隔离。验证 Progressive、Skill、Memory 三类 rail 热卸载后卡片与资源均被清理。 |

浏览器的 15/30 秒约束作用于执行策略卡片；CUA 的提前返回预算读取同一策略，保留 None 兜底和原有清理余量。补充跨 agent 配置隔离、渐进式转发和预构建子 agent 复用回归。

本次验证：Windows / Python 3.11，20 个相关测试文件共 444 通过、4 跳过，覆盖上述新增场景以及原有 MCP、重试、TaskTool、会话管理、浏览器和工具注册行为。首轮同组测试曾出现 1 项 MCP 边界计时失败；未改实现或放宽断言，单文件复测 15 项通过，完整组合复测全部通过。未连接真实模型或外部 MCP 服务。

全仓文档只读检查仍报告既有元数据、索引待同步和断链；本次两份受管文档的元数据未改，S_05 被报告的断链在原提交中已存在。未执行全仓文档整理。
