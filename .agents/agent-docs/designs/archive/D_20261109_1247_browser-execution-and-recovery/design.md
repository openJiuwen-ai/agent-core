---
id: D-20261109-1247-execution-and-recovery
type: D
title: 浏览器执行与恢复
slug: execution-and-recovery
stage: archive
status: shipped
author: henry hu
reviewers: []
created: '2026-11-09'
updated: '2026-11-13'
domain: harness
modules:
- browser-automation
scope: 浏览器任务的观察与决策移交、执行回执与本地恢复，以及完成状态和来源向父 Agent 的交付，并包含本次 invocation 的模型用量计量。
tags:
- browser-automation
- execution
- recovery
supersedes: D-20261113-0933-model-usage
related: []
files: []
archived-date: null
lifecycle_history:
- date: '2026-11-09'
  action: archive
  basis: 此日记录文档资产的归档管理操作；原始归档日期未载。
path_topic: browser-execution-and-recovery
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
---

# 浏览器执行与恢复

## 1. 设计定位与阅读说明

本文按当前代码和现行规约整理浏览器任务已实现的执行与恢复机制。任务可能经历观察失效、动作回执缺失或调用中断。父 Agent 需要区分已确认事实、未决副作用、真实阻塞和可继续的工作。

多版本分析原报告正文未找到。F_27 引用第 7、11 节，F_28 引用第 12 节，F_29 引用第 17 节，F_30 引用第 19 节，可选移交与恢复 F 引用第 22 节。F_30 和可选移交与恢复 F 分别记载了 release/v0.1.20 的验证基线；后一份另有 develop 集成记录。本次以可定位源码和现行规约校准设计范围。归档日期是本文的资产登记日期，历史审批和验收日期保持未知。§7 的链接指向各记录原有的实施与验证证据。

## 2. 目标与范围

- **观察与决策移交**。将本任务当前有效的观察、候选与来源交给决策层。派发时核实目标与权限，观察过期后使用现有读工具重新获取。
- **执行与恢复**。记录动作是否派发、已收到的回执和效果是否可判定。任务继续时复用合法的证据和状态，避免重复不确定的写操作。
- **完成与结果交付**。保留用户目标、可定位的来源、未完成或阻塞的原因，并通过现有结果契约交还父 Agent。
- **模型用量与结束日志**。记录 Browser 每次 invocation 的客户端调用用量，供诊断和观测。

适用范围限于 Core Browser Agent、工具与浏览器 runtime 的职责。站点认证策略、扩展安装、通用模型用量统计和跨进程浏览器调度各自独立。本文不把真实网站、模型、部署环境或跨进程恢复纳入已交付范围。

## 3. 现行契约与责任

[Harness 子代理与生命周期规约](../../../specs/harness/S_18_subagents-and-lifecycle.md) 定义浏览器的证据归属、共享资源、取消、决策与完成边界。[Harness 工具规约](../../../specs/harness/S_05_tools-contract.md) 定义工具层契约。

| 责任方 | 权威状态及职责 |
| --- | --- |
| 浏览器 runtime | 维护任务内观察、来源、执行事实、明确阻塞和结果传输。不同任务的观察和绑定分别处理。 |
| BrowserPolicyModel / 模型 | 依据原始目标和当前观察选择下一步。Jev 只在已给出的候选和能力范围内提出动作；业务完成判断仍基于目标和本任务证据。 |
| 工具派发与执行日志 | 按当前节点、动作能力和权限检查准入。回执区分目标预检、尝试及 ACK，按调用标识记录已知效果。 |
| Browser Agent / 父 Agent | Browser Agent 交还任务状态和来源证据。父 Agent 可用现有显式恢复入口处理明确遗漏，受原期限和配额约束。 |

## 4. 核心机制与边界

### 4.1 观察、目标绑定与移交

Probe、snapshot、find 和 evaluate 的结果进入现有任务观察窗口。来源记录保留查询或操作范围、页面来源和观察版本。可执行目标随页面和控件状态变化，历史来源仍可用来解释结果。Jev hybrid 通过当前任务候选编译标准工具调用，shadow 只记录建议。普通读操作可以直接使用既有读工具。

动作派发前按已有权限与执行能力重新核对精确目标。Jev 候选过期时结束该次派发，按现有路径交回原模型或重新读取。原生批处理可在重新观察并唯一匹配当前控件后换用新目标标识；过期 AX 引用和歧义目标仍被拒绝。常见移交采用可选 phase 卡；显式高级条件沿用原严格 schema。该选择减少简单读任务的管理步骤，同时保留需要精确业务目标绑定时的准入检查。

### 4.2 回执、未决副作用与恢复

phase 保存与执行回执复用现有任务 Session 和日志。预检拒绝能证明未执行时按原原因返回。多步调用保留已收到的步骤 ACK，后续步骤失败不会抹去前序结果。若外层超时拿不到步骤回执，相关效果可保持未知；ACK 与业务效果确认按各自证据判断。执行日志保留未决写入和有限的近期记录。写调用的标识仍存在于当前任务日志时，再次准备会被拒绝。效果未知时先通过现有观察或定向读取核实，避免自动重放有副作用的动作。

调用退出和任务阻塞分别维护。TaskTool 在传入恢复标识时校验它与当前查询的子会话一致，并检查终态是否允许恢复、期限及剩余次数。获准恢复会消耗一次配额。runtime 清理上一调用已消耗的迭代退出状态、旧摘要和可恢复的诊断状态，保留日志、来源、未决效果及仍生效的阻塞。恢复不延长原任务期限。取消沿流传播，停止并等待执行者收尾，再释放同进程、同浏览器标识的任务占用。

### 4.3 完成与父 Agent 交付

模型依据原始目标和任务观察判断业务完成。runtime 保留明确的执行终态、阻塞和来源证据；页面启发式信号、工具请求意图以及已收到的动作回执各自有适用范围。任务终态沿用 `completed`、`partial`、`blocked`。部分完成时交付已确认的事实和剩余工作；阻塞时提供已知原因。

结果从现有任务观察窗口投影给父 Agent。保留不同来源和范围的身份，超出文本预算时显式标注截断并提供适用的任务内回看入口。恢复后以本次有效结果形成摘要，避免把旧摘要当成新的完成证据。

### 4.4 模型用量与结束日志

Browser 在每次 invocation 初始化计量，结束时按 LLM、Jev 与合计输出 `task_end.model_usage`。计量涵盖已知用量与未知、失败、取消或在途调用状态，独立于任务完成和恢复判定。


#### 计量范围

状态日志在每次 `before_invoke` 创建新的 invocation ID 和计量状态，在 `after_invoke` 输出 `task_end.model_usage`，其中按 `llm`、`jev` 分组并给出 `total`。恢复后的 invocation 单独计量。历史 `model_calls` 保留模型决策窗口数，`model_usage` 统计客户端调用。同一个客户端调用内的重试不会另起一个计量项。 [状态日志](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/status_logging.py)

#### 客户端调用与未完成状态

策略包装的 LLM 与 Jev 在客户端调用边界计量。策略窗口标记使状态日志只在未由该包装路径计量时按回调补计，避免重复记账，也避免将派发前因截止时间拒绝的请求当成模型调用。流式 LLM 保留最后一次返回的累计用量，调用结束时只结算一次。未返回或部分返回 token 时，只累加可知值。失败、取消与未完成计入各自状态，`token_usage_complete` 表示该组是否还有未知用量。结束日志把仍在途的调用列为 pending，不等待 shadow 调用返回。 [客户端计量](../../../../../openjiuwen/harness/tools/browser_move/decision/policy_model.py) · [汇总实现](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/model_usage.py)

#### Session 快照与耗时

Session 的状态更新会递归合并字典，计量器先清空专用键，再同步写入完整快照。调用句柄包含 invocation ID 和 call ID。不同 invocation 的迟到结果被忽略，重复结算也不会重新入账。计量快照保存计数、调用标识和计时。 `task_end.elapsed_ms` 是本次任务的墙钟时间；`model_usage.total.elapsed_ms` 汇总模型调用等待时间，LLM 和 Jev 可能重叠。回调补计的时间可能包含回调开销。 [快照与结算](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/model_usage.py)

#### 验证设计与通过条件

使用模拟 LLM 与 Jev 覆盖用量完整、缺失、部分返回、流式累计、派发前拒绝、失败、取消与仍在途调用。核对每次调用只记一次，迟到句柄不能改写下一次 invocation，Session 写入不会恢复已删除的句柄。完成日志应报告 invocation 级统计；任务的执行与恢复仍按主设计的回执和状态契约验证。 [计量用例](../../../../../tests/unit_tests/harness/tools/browser_move/test_browser_model_usage.py)

## 5. 源码定位

| 源码 | 职责 |
| --- | --- |
| [Browser Agent 装配](../../../../../openjiuwen/harness/subagents/browser_agent.py) | 组装子代理、浏览器工具与输出指导 |
| [决策模型](../../../../../openjiuwen/harness/tools/browser_move/decision/policy_model.py) | 从当前观察和有界候选产生调用，处理 Jev 决策与原模型回退 |
| [阶段契约](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/phase_contract.py) | phase 约束、任务状态保存和移交投影 |
| [页面状态](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/page_state.py) | 页面版本、当前目标与原生路径的目标刷新 |
| [TaskTool](../../../../../openjiuwen/harness/tools/subagent/task_tool.py) | 查询身份、显式恢复准入、期限、次数和父 Agent 接收边界 |
| [执行日志](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/execution_journal.py) | 调用身份、步骤回执、执行不确定性和日志投影 |
| [运行时 Rail](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py) | 观察、动作派发、状态恢复和终态交付 |
| [浏览器服务注册表](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/service_registry.py) | 同进程内按浏览器身份协调任务占用及释放 |

## 6. 验证场景与通过条件

以下入口用于定位可复验行为。原执行环境、结果和遗留条件保存在 §7 的 F 中。

| 场景 | 通过条件 | 复验入口 |
| --- | --- | --- |
| 候选过期 | Jev 拒绝旧目标。原生路径只在刷新后唯一匹配时使用新的目标标识，过期 AX 引用仍被拒绝。 | [Jev 过期目标](../../../../../tests/unit_tests/harness/tools/browser_move/test_browser_jev_review.py)、[原生目标刷新](../../../../../tests/unit_tests/harness/tools/browser_move/test_browser_page_state.py) |
| 多步动作部分成功或外层超时 | 保留已收到的回执，缺少证据时维持效果未知。仍在日志中的重复写调用被拒绝，拒绝结果保留原未决效果。 | [回执诊断](../../../../../tests/unit_tests/harness/tools/browser_move/test_browser_receipt_diagnostics.py)、[重复调用与未决效果](../../../../../tests/unit_tests/harness/tools/browser_move/test_browser_runtime_simplification.py) |
| 上次达到迭代上限后显式恢复 | 获准恢复后清理已消耗的退出状态和旧摘要，原期限、有效阻塞及未决事实保持有效。 | [可选移交与恢复](../../../../../tests/unit_tests/harness/tools/browser_move/test_browser_optional_handoff_recovery.py)、[旧摘要与失败状态](../../../../../tests/unit_tests/harness/tools/browser_move/test_browser_shared_state_delivery.py) |
| 执行流取消或任务交接 | 先停止执行者并等清理结束，再释放任务占用。已经读取的证据按既有契约保留。 | [执行流中断](../../../../../tests/unit_tests/harness/tools/browser_move/test_browser_observation_cooperation.py)、[任务占用交接](../../../../../tests/unit_tests/harness/tools/browser_move/test_browser_task_integrity.py) |
| 多来源读取、交付及任务切换 | 父 Agent 可区分结果状态及来源，截断可辨识，新任务不会继承上一任务的移交或失败状态。 | [共享状态与来源交付](../../../../../tests/unit_tests/harness/tools/browser_move/test_browser_shared_state_delivery.py) |

## 7. 历史 F 与证据入口

直接实施范围以以下三组为准。归属关联于本次补录，原实施日期、原归属声明、验证结果和历史限制仍保存在各 F。

### 观察与决策移交

- [F_09「State and decisions」](../../../feature-impl/F_20260924_browser-runtime-phase-contract.md#state-and-decisions)。早期阶段契约与目标绑定、移交的历史实施。现行可选阶段条件和绑定边界见 [§4.1](#41-观察目标绑定与移交)及 [Subagents & Lifecycle S](../../../specs/harness/S_18_subagents-and-lifecycle.md)。
- [F_07_browser-jev-policy](../../../feature-impl/F_20260923_browser-jev-policy.md)。决策模式、受限候选编译和原模型回退。
- [F_08_browser-jev-handover](../../../feature-impl/F_20260923_browser-jev-handover.md)。任务内观察、动作准入与回退移交。
- [F_12_browser-jev-shared-observation](../../../feature-impl/F_20260924_browser-jev-shared-observation.md)。读工具共享观察、证据和本地执行边界。
- [F_13_browser-local-decision-loop](../../../feature-impl/F_20260925_browser-local-decision-loop.md)。以现有 PageState、phase 和回执形成局部决策闭环。
- [F_15_browser-jev-decision-context](../../../feature-impl/F_20260929_browser-jev-decision-context.md)。决策上下文、候选信息与失败移交。
- [F_21_browser-decision-observation-handoff](../../../feature-impl/F_20261013_browser-decision-observation-handoff.md)。固定 reader 观察和独立的候选准入。
- [F_23_browser-reader-admission-and-stale-recovery](../../../feature-impl/F_20261013_browser-reader-admission-and-stale-recovery.md)。过期观察的移交、定向刷新与来源保留。
- [F_27_browser-local-intent-and-reader-decisions](../../../feature-impl/F_20261014_browser-local-intent-and-reader-decisions.md)。局部意图、reader 绑定与同一请求的决策口径。

### 执行、回执与恢复

- [F_16「Decisions and state」](../../../feature-impl/F_20260929_browser-lean-guards.md#decisions-and-state)。当时的 lean 试验通过开关绕过 strict 购物车证明，并验证未派发与未知效果的区分。移除 strict 购物车证明协议和改用按进度预算属于原节记录的延期项。现行未派发与未知效果的判定见 [§4.2](#42-回执未决副作用与恢复)及[执行回执实现](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/execution_journal.py)。
- [F_05_browser-task-integrity](../../../feature-impl/F_20260916_browser-task-integrity.md)。任务范围证据与目标归属、取消时停止执行者。
- [F_10_browser-runtime-simplification](../../../feature-impl/F_20260924_browser-runtime-simplification.md)。可选 phase、明确回执和统一观察。
- [F_11_browser-p0-closure](../../../feature-impl/F_20260924_browser-p0-closure.md)。可执行意图、恢复移交和终态事实。
- [F_17_browser-runtime-reduction](../../../feature-impl/F_20261007_browser-runtime-reduction.md)。简化运行门禁、局部移交和完成协议。
- [F_18_browser-receipts-and-local-continuity](../../../feature-impl/F_20261008_browser-receipts-and-local-continuity.md)。区分未执行与不确定执行，保留同任务连续性。
- [F_22_browser-receipts-and-local-recovery](../../../feature-impl/F_20261013_browser-receipts-and-local-recovery.md)。回执、来源绑定与本地恢复。
- [F_24_browser-dispatch-facts-and-local-recovery](../../../feature-impl/F_20261013_browser-dispatch-facts-and-local-recovery.md)。派发前失败与过期目标的恢复边界。
- [F_25_browser-local-capabilities-and-recovery](../../../feature-impl/F_20261013_browser-local-capabilities-and-recovery.md)。执行事实、现有截止时间和局部恢复。
- [F_30_browser-output-and-dispatch-contracts](../../../feature-impl/F_20261022_browser-output-and-dispatch-contracts.md)。结构化失败、阶段绑定、原语回执与注册能力。
- [F_20261029_1852_optional-handoff-and-resume](../../../feature-impl/F_20261029_1852_optional-handoff-and-resume.md)。可选移交、恢复授权与调用退出清理。

### 完成与结果交付

- [F_06_browser-execution-and-completion](../../../feature-impl/F_20260922_browser-execution-and-completion.md)。页面归属、结果证据与完成判定。
- [F_19_browser-observation-first-results](../../../feature-impl/F_20261008_browser-observation-first-results.md)。观察优先、外部输出契约与父 Agent 交付。
- [F_26_browser-fact-handoff-and-stream-diagnostics](../../../feature-impl/F_20261014_browser-fact-handoff-and-stream-diagnostics.md)。正常与异常输出的事实投影。
- [F_28_browser-source-and-local-continuity](../../../feature-impl/F_20261016_browser-source-and-local-continuity.md)。来源窗口、局部 phase 和可继续信息。
- [F_29_browser-shared-state-and-source-delivery](../../../feature-impl/F_20261021_browser-shared-state-and-source-delivery.md)。完整任务快照和保留来源交付。

### 模型用量实施记录

- [F_14 Browser 模型用量计量](../../../feature-impl/F_20260925_browser-model-usage-summary.md)。计量和日志汇总见[第 4.4 节计量摘要](design.md#44-%E6%A8%A1%E5%9E%8B%E7%94%A8%E9%87%8F%E4%B8%8E%E7%BB%93%E6%9D%9F%E6%97%A5%E5%BF%97)。

### 关联设计补充

- [DeepAgent 执行收尾与结果交付](../D_20261113_0933_deep-agent-completion/design.md)。
- [原 Browser 模型用量 D](../D_20261113_0933_browser-model-usage/design.md)保留合并前的设计和验证条件。

## 8. 合并记录

2026-11-13，按本会话确认将计量并入本文的 §4.4 及专题附件。原归档日期及此前验证仍对应原执行与恢复范围。

2026-12-17，原专题附件的中文计量摘要已完整并入本文 §4.4。原实施资料的版本定位见本页“原始 F 资料的固定版本”。


### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_14_browser-model-usage-summary.md · Decisions and state](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/.agents/agent-docs/features/harness/F_14_browser-model-usage-summary.md#decisions-and-state)。
