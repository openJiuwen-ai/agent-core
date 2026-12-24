---
title: 实施与决策 F索引
author: yangzequ
author_email: yangzequ1@huawei.com
generated: true
---

# 实施与决策 F索引

由 sync_documents.py 从文档 frontmatter 自动生成；请修改源文档后重新生成，不手工维护。

按模块分组；跨模块文档在各相关分组展示。

## 模块导航

| 模块 |
|---|
| [agent-evolving](#module-agent-evolving) |
| [agent_teams](#module-agent_teams) |
| [agent_teams/harness](#module-agent_teams-harness) |
| [agent_teams/memory](#module-agent_teams-memory) |
| [agent_teams/observability](#module-agent_teams-observability) |
| [agent_teams/rails](#module-agent_teams-rails) |
| [agent_teams/security](#module-agent_teams-security) |
| [core.runner.resources_manager](#module-core-runner-resources_manager) |
| [core.session.tracer](#module-core-session-tracer) |
| [core/sys_operation](#module-core-sys_operation) |
| [events](#module-events) |
| [extensions.tracer_otel](#module-extensions-tracer_otel) |
| [extensions/observability](#module-extensions-observability) |
| [extensions/tracer_otel](#module-extensions-tracer_otel) |
| [harness](#module-harness) |
| [harness/observability](#module-harness-observability) |
| [harness/rails](#module-harness-rails) |
| [harness/rails/security](#module-harness-rails-security) |
| [harness/rails/skills](#module-harness-rails-skills) |
| [harness/security](#module-harness-security) |
| [harness/subagents](#module-harness-subagents) |
| [harness/tools/browser_move](#module-harness-tools-browser_move) |
| [harness/tools/browser_move/playwright_runtime](#module-harness-tools-browser_move-playwright_runtime) |
| [harness/tools/shell/bash](#module-harness-tools-shell-bash) |
| [rsi/harness_rsi/evaluator](#module-rsi-harness_rsi-evaluator) |

<a id="module-agent_teams"></a>

## agent_teams

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_100_harness-system-prompt-modes](F_20260911_harness-system-prompt-modes.md) | F | Codex / DSH 系统提示词保留与替换模式 | alan_cheng | 待核实 |
| [F_112_harness-protocol-trajectory-observation](F_20260917_harness-protocol-trajectory-observation.md) | F | F_112 三方 harness 成员的轨迹观测：协议事件驱动 | alan_cheng | 待核实 |
| [F_113_external-harness-builtin-model-selection](F_20260918_external-harness-builtin-model-selection.md) | F | F_113 三方 harness 成员的内置模型切换与 effort 调整 | alan_cheng | 待核实 |
| [F_114_swarmflow-thirdparty-agent](F_20260921_swarmflow-thirdparty-agent.md) | F | Swarmflow 三方 Agent 接入（`options.agent_type` → Claude Code / Codex） | chenchunzhou | 待核实 |
| [F_117_third-party-harness-provider-members](F_20261012_third-party-harness-provider-members.md) | F | F_117 三方 harness provider 作为团队外部成员 | alan_cheng | 待核实 |
| [F_118_task-scoped-member-lifetime](F_20261013_task-scoped-member-lifetime.md) | F | 调度模式：任务内联成员与成员退场策略（短生命周期成员） | alan_cheng | 待核实 |
| [F_124_monitor-message-template-meta](F_20261016_monitor-message-template-meta.md) | F | Monitor 透出框架模板消息的 meta | alan_cheng | 待核实 |
| [F_125_team-expert-catalog-and-spawn](F_20261020_team-expert-catalog-and-spawn.md) | F | Team 专家目录与按模板拉起专家成员 | alan_cheng | 待核实 |
| [F_128_scheduled-member-subtasks](F_20261023_scheduled-member-subtasks.md) | F | 调度模式：成员拆分子任务（父任务挂起 / 恢复） | alan_cheng | 待核实 |
| [F_129_task-revision-and-staleness](F_20261025_task-revision-and-staleness.md) | F | 任务版本与过期感知：任务被修改后，执行者一定能知道 | alan_cheng | 待核实 |
| [F_20261022_2319_inline-member-worktree-isolation](F_20261022_2319_inline-member-worktree-isolation.md) | F | 调度模式内联成员支持 worktree 隔离 | alan_cheng | 无独立 D：对 F_118 内联成员参数遗漏的小范围补齐，复用既有 `isolation` 契约，无独立设计 |
| [F_20261110_1912_view-task-names-the-assignee-and-its-status](F_20261110_1912_view-task-names-the-assignee-and-its-status.md) | F | view_task 点名负责人及其成员状态 | alan_cheng | 无独立 D：小范围渲染与读取增强，方案在会话中与需求方确认，未单独立 D 文档 |
| [F_20261117_1752_host-managed-group-member](F_20261117_1752_host-managed-group-member.md) | F | 宿主管理群成员角色 | weichenhao | jiuwenclaw/D-20261116-1201-colleague-swarmchat-membership（非本仓或待定位） |

<a id="module-agent_teams-harness"></a>

## agent_teams/harness

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F-20261118-1150-team-document-memory](F_20261118_1150_team-document-memory.md) | F | Team 接入 Jiuwen 文档记忆 | Wang Tao | 无独立 D：依据 D-20261113-2017-jiuwen-memory-team-upgrade 及已确认的跨仓 Team 方案。 |

<a id="module-agent_teams-memory"></a>

## agent_teams/memory

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F-20261118-1150-team-document-memory](F_20261118_1150_team-document-memory.md) | F | Team 接入 Jiuwen 文档记忆 | Wang Tao | 无独立 D：依据 D-20261113-2017-jiuwen-memory-team-upgrade 及已确认的跨仓 Team 方案。 |

<a id="module-agent_teams-observability"></a>

## agent_teams/observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261123_1804_observability-export-gate](F_20261123_1804_observability-export-gate.md) | F | 采集需求与导出需求拆分：observability 导出闸门 | hh0205 | 无独立 D：落实 GitCode jiuwenswarm issue 4327 第 3 条（trajectory_ui 不能影响 observability 功能）的 Core 侧能力，无独立 D 文档。 |

<a id="module-agent_teams-rails"></a>

## agent_teams/rails

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |

<a id="module-agent_teams-security"></a>

## agent_teams/security

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |

<a id="module-core-runner-resources_manager"></a>

## core.runner.resources_manager

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261105_1405_otel-decorator-llm-telemetry](F_20261105_1405_otel-decorator-llm-telemetry.md) | F | 装饰器 llm span 遥测纯新增（弃外保内） | yidaaichixia | 无独立 D：方案在遥测重构评审讨论与 GitCode PR 线程（!3570/!3571 撤回后重做为纯新增线）中确认，无独立 D 文档。 |

<a id="module-core-session-tracer"></a>

## core.session.tracer

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261105_1405_otel-decorator-llm-telemetry](F_20261105_1405_otel-decorator-llm-telemetry.md) | F | 装饰器 llm span 遥测纯新增（弃外保内） | yidaaichixia | 无独立 D：方案在遥测重构评审讨论与 GitCode PR 线程（!3570/!3571 撤回后重做为纯新增线）中确认，无独立 D 文档。 |

<a id="module-core-sys_operation"></a>

## core/sys_operation

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261104_1720_tool-execution-environment](F_20261104_1720_tool-execution-environment.md) | F | 工具执行环境作用域 | alan_cheng | 无独立 D：无独立 D；在现有 harness 工具调用与 team 会话存储契约上的小范围扩展。 |

<a id="module-agent-evolving"></a>

## agent-evolving

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261222_1454_trainer-update-admission](F_20261222_1454_trainer-update-admission.md) | F | Trainer 更新准入与保留版本 | yangchunwanwusheng | 无独立 D：单模块、默认关闭的小范围扩展，未单独出设计文档；取舍记录在本文。 |

<a id="module-events"></a>

## events

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261223_1318_extension-skill-register](F_20261223_1318_extension-skill-register.md) | F | 扩展事件 skill.register 与目录组合工具实现归档 | yangzequ | D-20261223-1055-extension-skill-register（非本仓或待定位） |
| [F_20261223_2119_extension-rail-register](F_20261223_2119_extension-rail-register.md) | F | 扩展事件 rail.register 契约与 DeepAgent 装配拦截实现归档 | yangzequ | D-20261222-1956-extension-rail-register（非本仓或待定位） |

<a id="module-extensions-tracer_otel"></a>

## extensions.tracer_otel

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261105_1405_otel-decorator-llm-telemetry](F_20261105_1405_otel-decorator-llm-telemetry.md) | F | 装饰器 llm span 遥测纯新增（弃外保内） | yidaaichixia | 无独立 D：方案在遥测重构评审讨论与 GitCode PR 线程（!3570/!3571 撤回后重做为纯新增线）中确认，无独立 D 文档。 |

<a id="module-extensions-observability"></a>

## extensions/observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261123_1804_observability-export-gate](F_20261123_1804_observability-export-gate.md) | F | 采集需求与导出需求拆分：observability 导出闸门 | hh0205 | 无独立 D：落实 GitCode jiuwenswarm issue 4327 第 3 条（trajectory_ui 不能影响 observability 功能）的 Core 侧能力，无独立 D 文档。 |

<a id="module-extensions-tracer_otel"></a>

## extensions/tracer_otel

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261104_2034_converge-tpot-attr-key](F_20261104_2034_converge-tpot-attr-key.md) | F | TPOT 属性键收敛（inter_token_latency_ms → tpot_ms） | weixin_39960157 | 无独立 D：键名纠错类变更；"one fact, one key / no reader fallback chain" 的规范依据为 observability/semconv.py 成文评注（b0134c30d 引入、544ea2838 重申），无独立方案取舍需要设计文档。 |

<a id="module-harness"></a>

## harness

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261027_1810_ttse-plugin-runtime](F_20261027_1810_ttse-plugin-runtime.md) | F | TTSE 插件构造上下文与关闭生命周期 | xinyang_bali | 无独立 D：用户确认执行外部 TTSE Rail 插件适配方案，原文位于 D:/files/自演进/方案/ttse适配code agent。 |
| [F_20261104_1720_tool-execution-environment](F_20261104_1720_tool-execution-environment.md) | F | 工具执行环境作用域 | alan_cheng | 无独立 D：无独立 D；在现有 harness 工具调用与 team 会话存储契约上的小范围扩展。 |
| [F_20261223_1318_extension-skill-register](F_20261223_1318_extension-skill-register.md) | F | 扩展事件 skill.register 与目录组合工具实现归档 | yangzequ | D-20261223-1055-extension-skill-register（非本仓或待定位） |
| [F_20261223_2119_extension-rail-register](F_20261223_2119_extension-rail-register.md) | F | 扩展事件 rail.register 契约与 DeepAgent 装配拦截实现归档 | yangzequ | D-20261222-1956-extension-rail-register（非本仓或待定位） |
| [F_30_browser-output-and-dispatch-contracts](F_20261022_browser-output-and-dispatch-contracts.md) | F | Browser output limits and local dispatch contracts | ShowHsiang | 无独立 D：Implements the approved multiversion analysis section 19 using existing browser contracts. |

<a id="module-harness-observability"></a>

## harness/observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261123_1804_observability-export-gate](F_20261123_1804_observability-export-gate.md) | F | 采集需求与导出需求拆分：observability 导出闸门 | hh0205 | 无独立 D：落实 GitCode jiuwenswarm issue 4327 第 3 条（trajectory_ui 不能影响 observability 功能）的 Core 侧能力，无独立 D 文档。 |

<a id="module-harness-rails"></a>

## harness/rails

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F-20261107-1700-coding-document-memory](F_20261107_1700_coding-document-memory.md) | F | Coding 文档记忆 Rail | Wang Tao | 无独立 D：依据本会话已确认的跨仓 Coding 文档记忆方案及后续交互轮次复用决定；AutoMemory 保留宿主原有开关。 |
| [F-20261118-1150-team-document-memory](F_20261118_1150_team-document-memory.md) | F | Team 接入 Jiuwen 文档记忆 | Wang Tao | 无独立 D：依据 D-20261113-2017-jiuwen-memory-team-upgrade 及已确认的跨仓 Team 方案。 |

<a id="module-harness-rails-security"></a>

## harness/rails/security

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |

<a id="module-harness-rails-skills"></a>

## harness/rails/skills

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |

<a id="module-harness-security"></a>

## harness/security

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |
| [F_20261204_1005_permission-engine-p4-partial-removal](F_20261204_1005_permission-engine-p4-partial-removal.md) | F | P4 第二批删除旧内嵌权限引擎（部分完成，两处存活调用方停批） | GYHHelloworld | 无独立 D：无独立 D：删除范围与裁决依据外部文档《shield整合-任务规划.md》P4 表 / 3.3 节完成标准 / 第 6 章硬约束与《P1-shield整合设计.md》§4.2 目标布局，属 P4 既定方案实施。 |

<a id="module-harness-subagents"></a>

## harness/subagents

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261029_1852_optional-handoff-and-resume](F_20261029_1852_optional-handoff-and-resume.md) | F | Optional browser handoff recovery and invocation-exit lifecycle | ShowHsiang | 无独立 D：Implements the approved consolidated multiversion report section 22 using existing browser contracts. |
| [F_20261208_1357_browser-tool-ownership](F_20261208_1357_browser-tool-ownership.md) | F | 并发浏览器子代理工具所有权隔离 | ShowHsiang | 无独立 D：按用户确认的 jiuwenswarm issue 14233 现场分析修复现有所有权与任务清理契约，无独立设计。 |

<a id="module-harness-tools-browser_move"></a>

## harness/tools/browser_move

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261029_1852_optional-handoff-and-resume](F_20261029_1852_optional-handoff-and-resume.md) | F | Optional browser handoff recovery and invocation-exit lifecycle | ShowHsiang | 无独立 D：Implements the approved consolidated multiversion report section 22 using existing browser contracts. |

<a id="module-harness-tools-browser_move-playwright_runtime"></a>

## harness/tools/browser_move/playwright_runtime

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261208_1357_browser-tool-ownership](F_20261208_1357_browser-tool-ownership.md) | F | 并发浏览器子代理工具所有权隔离 | ShowHsiang | 无独立 D：按用户确认的 jiuwenswarm issue 14233 现场分析修复现有所有权与任务清理契约，无独立设计。 |

<a id="module-harness-tools-shell-bash"></a>

## harness/tools/shell/bash

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |

<a id="module-rsi-harness_rsi-evaluator"></a>

## rsi/harness_rsi/evaluator

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |
