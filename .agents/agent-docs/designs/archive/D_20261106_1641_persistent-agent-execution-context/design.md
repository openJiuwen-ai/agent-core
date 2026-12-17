---
id: D-20261106-1641-persistent-agent-execution-and-context
type: D
title: Persistent Agent 上下文、窗口与会话历史
slug: persistent-agent-execution-and-context
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-06'
updated: '2026-11-06'
domain: harness
modules:
- persistent-agent
legacy_module_refs:
- openjiuwen/harness/persistent_agent
scope: 包含输入组装、会话状态白名单、检查点、轮转归档及关键词历史检索；不提供精确业务崩溃恢复或 Core 知识端口接入。
plan: ../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md
files: []
related:
- D-20261106-1713-persistent-agent-construction-and-isolation
- D-20261106-1713-persistent-agent-execution-and-confirmation
archived-date: null
legacy_plan: ../../../implementation-records/persistent-agent-development-plan.md
path_topic: persistent-agent-execution-context
lifecycle_history:
- date: '2026-11-07'
  action: archive
  basis: 此日记录文档资产的归档管理操作；原始归档日期未载。
related_history:
- date: '2026-11-30'
  action: merge-design-references
  previous:
  - D-20261106-1713-persistent-agent-construction-and-isolation
  - D-20261106-1713-persistent-agent-execution-and-confirmation
  - jiuwenswarm/D-20261106-1641-jiuwenmate-persistent-agent-host-integration
  - jiuwenswarm/D-20261106-1713-jiuwenmate-workspace-resources-and-knowledge
  basis: 宿主契约合并到请求执行运行时，当前关联改指承接 D，原 related 列表完整保留。
source_path_date: null
source_path_date_note: 原设计输入 F_06_window-assembly、F_11_window-management、F_12_session-history-search、F_17_session-state-record 未提供唯一原日期。
related_pending:
- jiuwenswarm/D-20261106-1713-jiuwenmate-request-dispatch-and-control
- jiuwenswarm/D-20261106-1713-jiuwenmate-workspace-resources-and-knowledge
related_note: 这些专题原稿的身份已核实，待配套专题落地后补正式 related；本次仅保留可独立核验的当前关联。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
source_plan: ../../../development-plans/P_20261025_persistent-agent.md#plan-D-20261106-1641-persistent-agent-execution-and-context
---

# Persistent Agent 上下文、窗口与会话历史

## 1. 设计定位与阅读说明

在同一 Session 的多次 Request 中保留可信工作事实，按安全边界保存与轮转窗口，并允许本 Agent 查证本 Session 的历史归档。

本专题以独立目标、职责和验收边界组织 4 个历史实施单元。正文说明机制和通过条件；附件保存原方案输入，F 保存实际实施、真实确认、验证结果及偏差。本文为历史方案的补整理资产，生命周期按第 10 节的既有实施与交付依据校准；不追认缺失的历史审批或验收。

## 2. 背景、目标与范围

### 2.1 背景与问题

同一 Session 会连续处理多个 Request，输入组装、完整轮次保存、容量轮转及历史查证共同决定模型下一轮看到什么。它们共享窗口状态与归档提交边界，因此在一份 D 中定义上下文连续性，再由四个 F 分别验证。

### 2.2 范围与非目标

包含输入组装、会话状态白名单、检查点、轮转归档及关键词历史检索；不提供精确业务崩溃恢复或 Core 知识端口接入。

本次拆分不更改运行代码、持久化结构或公开 API，也不追认真实平台或生产部署已经完成联合验收。原 PA/JM 验收编号和证据继续从相关 F 与附件定位。

## 3. 设计约束、假设与待决问题

- 模块依据：[概览](../../../architecture/harness/persistent-agent/overview.md)、[架构](../../../architecture/harness/persistent-agent/architecture.md)。以已核实代码和当前 S 校准设计，不用旧方案覆盖现行接口。
- 现行契约：[S_03_context-and-windows](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_03_context-and-windows.md)；正文不复制第二套字段定义。
- 第 5 节源码映射和下表是设计输入，不是本次运行测试报告；所有原执行结果仍在 F，未知环境与平台条件不能由替身结果补齐。

| 实施单元 | 当前代码输入 | 适用边界 |
| --- | --- | --- |
| [F_06](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_06_window-assembly.md) | seams.window_assembler 返回 ExecutionWindowAssembler，窗口组装已接入正式执行链。 | knowledge 端口非空时仍拒绝 PA-13 知识导航；不能把组装组件或群端口存在当作全部知识与续做能力开放。 |
| [F_11](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_11_window-management.md) | ACTIVE_WINDOW_SWITCH_ENABLED 当前为 False：入口主动判断及 new_context 工具注册关闭；启用 window_management 时仍安装 WindowSwitchManager。 | 框架容量兜底与主动换窗必须区分；历史主动换窗方案保留为设计依据，不描述成当前默认开放行为。 |
| [F_12](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_12_session-history-search.md) | PersistentSessionHistorySearchTool 已在 Spec 装配，并通过 WindowStore.search 搜索绑定 Agent 与 Session 的归档。 | 历史检索组件存在不代表 PA-18 正式续做入口放行；真实存储适配仍须按部署验证。 |
| [F_17](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_17_session-state-record.md) | seams.session_state_store 返回 WindowStore 支撑的 ExecutionStateStore；SessionStateRecord 定义保存结构。 | 会话快照、窗口轮转与精确崩溃恢复是不同语义；不能以快照存在宣称正式续做已放行。 |

## 4. 总体方案与设计取舍

### 4.1 机制与责任

ExecutionWindowAssembler 从最新状态追加执行头、临时背景和原任务；ExecutionStateStore/WindowStore 编解码白名单状态并在完整轮次边界保存。WindowSwitchManager 先核对候选、归档旧窗，再提交新状态，运行时上下文仅在提交后替换；归档用于查证而非当前指令。PersistentSessionHistorySearchTool 绑定 Agent/Session，搜索归档并返回 found/empty/incomplete/failed 及截断标记。

### 4.2 选择、依据与代价

以下整理现有代码和历史方案体现的取舍，不声称本次重新评估或批准了新的候选。原文中真实讨论过的替代方案保留在附件；未记录的候选不补造。

1. 保留完整归档与稳定窗口元数据便于查证，不能仅保存摘要；代价是存储与编解码边界必须验证。
2. 主动切换与容量兜底共用轮转流水线，但当前 ACTIVE_WINDOW_SWITCH_ENABLED=False，不注册 new_context 或运行入口主动判断。
3. 持久化白名单避免保存任意 Session 对象；因此新状态字段必须显式纳入编解码和兼容策略。

### 4.3 正常链路与完成条件

1. 加载并验证 SessionStateRecord；记录损坏时失败关闭，不将其当作首次空窗。
2. 新任务在保存历史末尾追加本次执行头与输入；当前群背景按读取游标处理，触发消息不重复注入。
3. 完整 ReAct 轮次结束后持久化检查点；容量兜底在安全边界准备新窗并核对保留必要事实。
4. 先归档后提交轮转状态，提交成功再替换内存；检索只返回本 Agent/Session 的归档，并保留完整性信息。

```mermaid
sequenceDiagram
  participant A as Agent
  participant M as WindowSwitchManager
  participant S as WindowStore
  participant C as 运行时上下文
  A->>M: 到达安全边界，检查容量或已允许的申请
  M->>S: 核对并归档旧窗
  S-->>M: 归档结果
  M->>S: 提交新状态与轮转元数据
  S-->>M: 状态提交结果
  M->>C: 提交后替换窗口
  Note over M,C: 普通通知不替代状态提交
```

## 5. 详细设计

### 5.1 数据、身份与状态权威

SessionStateRecord、RecordCheckpoint、RecordRollover 和归档索引分别描述当前状态、可核对快照、轮转提交与历史导航。索引不是归档原文；last_rollover 不是业务终态。状态中的中断现场与 tool result 占位必须保持配对。

### 5.2 错误、失败与副作用

加载、解码或身份错误明确拒绝；保存失败不能继续宣称成功。归档成功而状态未提交时，只按可核验的源快照与候选指纹恢复轮转，不放宽身份。搜索不完整或失败不得被显示为没有历史，结果截断与扫描完整性分开。

### 5.3 并发、顺序与提交边界

同一 Session 由宿主串行使用；检查点和轮转只在完整工具轮次或已定义入口边界进行，不在半个工具批次中提交。窗口身份、Request、配置指纹及来源快照参与恢复核对；普通 window.switched 通知丢失不回滚已提交状态。

### 5.4 代码职责与接口定位

下表只列当前实际存在的职责入口，详细签名和字段以链接代码为准；不把计划文件填成已有实现。

| 源码 | 当前职责入口 | 对应实施单元 |
| --- | --- | --- |
| [openjiuwen/harness/persistent_agent/execution/window_assembly.py](../../../../../openjiuwen/harness/persistent_agent/execution/window_assembly.py) | ExecutionWindowAssembler | F_06 |
| [openjiuwen/harness/persistent_agent/execution/seams.py](../../../../../openjiuwen/harness/persistent_agent/execution/seams.py) | session_state_store、window_assembler、continuation_support、group_message_reader | F_06, F_17 |
| [openjiuwen/harness/persistent_agent/schema/spec.py](../../../../../openjiuwen/harness/persistent_agent/schema/spec.py) | PersistentAgentSpec | F_11, F_12 |
| [openjiuwen/harness/persistent_agent/execution/window_management.py](../../../../../openjiuwen/harness/persistent_agent/execution/window_management.py) | restore_rollover_candidate、WindowSwitchManager | F_11 |
| [openjiuwen/harness/persistent_agent/execution/entries.py](../../../../../openjiuwen/harness/persistent_agent/execution/entries.py) | redact_arguments、execute_persistent_request、resume_persistent_request、abort_persistent_request | F_11 |
| [openjiuwen/harness/persistent_agent/tools/session_history.py](../../../../../openjiuwen/harness/persistent_agent/tools/session_history.py) | PersistentSessionHistorySearchTool | F_12 |
| [openjiuwen/harness/persistent_agent/execution/session_state.py](../../../../../openjiuwen/harness/persistent_agent/execution/session_state.py) | session_key_prefix、WindowStore、unpaired_tool_calls、patch_stopped_calls | F_12, F_17 |
| [openjiuwen/harness/persistent_agent/schema/session_record.py](../../../../../openjiuwen/harness/persistent_agent/schema/session_record.py) | RecordEnding、RecordCheckpoint、RecordRollover、WindowArchivePayload | F_17 |

### 5.5 附件与原决定的适用范围

- F_06 的群背景以当前 group_message 分支及可信群端口为准；端口存在不表示所有请求自动追加群背景，knowledge 端口仍未开放。
- F_11 中主动入口判断和 new_context 是历史设计；当前主动开关为 False，启用 window_management 时容量兜底保留。
- F_12 的模型搜索参数只有 query / limit；execution_id 是 WindowStore.list_archives 的可选内部归档过滤，不能作为搜索工具任意跨执行读取的参数。
- F_17 保存当前会话状态和可核对轮转现场，不能据此宣称精确业务恢复或正式 continuation 已开放。

附件按原 F 的来源保存历史目标、约束、备选和预期场景，可能包含已被后续修订替代的决定。与当前接口不符时先读本专题的代码输入和相应 F 的演进记录；不能因文件在 proposals 中就重新采用旧草案。

## 6. 影响面与实施设计

### 6.1 独立实施与验证单元

| 实施单元 | 实施记录与独立边界 | 现有回归入口 |
| --- | --- | --- |
| F_06 | [F_06 Persistent Agent 按 Execution 组装窗口：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_06_window-assembly.md) | [test_window_assembly.py](../../../../../tests/unit_tests/harness/persistent_agent/test_window_assembly.py) |
| F_11 | [F_11 Persistent Agent 上下文窗口管理：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_11_window-management.md) | [test_window_management.py](../../../../../tests/unit_tests/harness/persistent_agent/test_window_management.py)、[test_window_decision.py](../../../../../tests/unit_tests/harness/persistent_agent/test_window_decision.py) |
| F_12 | [F_12 Persistent Agent Session 历史窗口检索：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_12_session-history-search.md) | [test_session_history.py](../../../../../tests/unit_tests/harness/persistent_agent/test_session_history.py) |
| F_17 | [F_17 Persistent Agent 会话状态记录的加载与保存：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_17_session-state-record.md) | [test_session_state.py](../../../../../tests/unit_tests/harness/persistent_agent/test_session_state.py) |

最低开发前置是取得本专题实际消费的已有 DTO、可信上下文、配置或端口，可用可控时钟、存储和平台替身独立验证本职责。真实模型、应用凭据或平台条件只在相应联合验收中要求；不把所有关联专题互相列为必须等待的开工条件。

协作与契约阅读入口：[Persistent Agent 构造、协议与调用隔离](../D_20261106_1713_persistent-agent-construction-and-isolation/design.md)、[Persistent Agent 执行入口与原生确认恢复](../D_20261106_1713_persistent-agent-execution-and-confirmation/design.md)、JiuwenMate Core 宿主契约适配（原入口待配套交付）、JiuwenMate 工作空间、资源与知识装配（原入口待配套交付）。跨仓契约在其归属仓维护，不把对端内部机制复制成另一份相同方案。

### 6.2 文档与交付同步

进度、负责人和原验收编号由 [既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md) 维护。本次仅调整 D/F/附件归属和导航；后续实现若改变目标或关键契约须重新确认，实际执行与偏差归 F，契约变化再同步相应 S。

## 7. 兼容与迁移

沿用既有 V1 编码和候选版本兼容规则，不因本次拆分更改记录结构。当前主动开关为 False，window_management 开启时容量兜底仍保留；knowledge 端口非空仍拒绝。历史新窗协议和已替代设计仅作背景。

文件迁移保留 F 的稳定 id、原作者、日期、历史验证和未知关联；附件 source_id、作者与原设计正文保留，路径和所属专题链接随迁移更新。不安装新钩子、不更改部署配置或进行数据迁移。

## 8. 验证设计与通过条件

下表汇总本专题可独立检查的场景，不替代附件和开发计划中的原 PA/JM 编号，也不登记新的通过结果。回归入口见第 6 节；执行版本、命令、失败和真实环境证据只写入对应 F。

| 场景 | 准备与操作 | 通过条件 |
| --- | --- | --- |
| 保存、轮转和查证 | 以本地真实 Agent、可控 KV 和模型输入检查运行多轮，触发容量边界后检索旧窗。 | 原始工作事实可回查，状态提交后才换内存，检索限定当前 Agent/Session。 |
| 崩溃窗口与坏数据 | 在归档后、状态提交前注入失败，并构造坏版本、身份不符或索引缺失。 | 仅从可核对快照恢复；坏数据失败关闭，incomplete/failed 不混为 empty。 |
| 当前默认与隔离 | 保持主动开关 False，检查工具声明、入口判断及容量兜底，再运行不同 Session。 | 没有主动 new_context/入口判断，内部兜底保留；没有跨 Session 历史或状态泄漏。 |

并发、超时和故障场景需控制实际执行顺序并独立观察最终状态或副作用；仅看到返回文案、快照或队列接受不足以判定通过。涉及真实平台、模型、生产存储与部署依赖时，组件验证与真实联调分别记录，不能相互替代。

## 9. 设计风险与已知限制

窗口轮转一致性恢复不等于精确业务执行恢复；真实 KV 持久性、provider 容量与跨重启行为需独立验收。

原 F 中已经发现的缺陷、未实现项和验证缺口继续在原处维护；本稿只明确本目标成立的前提和边界。若前提或外部协议变化，先核对对应接口和真实消费者，不由文档整理自动扩大能力范围。

## 10. 按日期记录的评审与设计修订

原标识 D-20261106-1641-persistent-agent-execution-and-context、作者及创建日期保持不变。原题名为“Persistent Agent 执行、上下文与宿主交接设计（历史整理稿）”，此前覆盖 19 份 F；本次将其范围收窄为“Persistent Agent 上下文、窗口与会话历史”。其余目标拆到以下专题，不将原方案整体标为已交付、被否定或重新批准。

| 拆分后专题 | 继承的实施单元 |
| --- | --- |
| [Persistent Agent 构造、协议与调用隔离](../D_20261106_1713_persistent-agent-construction-and-isolation/design.md) | F_01, F_02, F_03, F_04 |
| [Persistent Agent 执行入口与原生确认恢复](../D_20261106_1713_persistent-agent-execution-and-confirmation/design.md) | F_05, F_24 |
| [Persistent Agent 上下文、窗口与会话历史](design.md) | F_06, F_11, F_12, F_17 |
| [Persistent Agent 工作空间访问与工具副作用](../D_20261106_1713_persistent-agent-workspace-and-tool-effects/design.md) | F_14, F_15, F_16 |
| [Persistent Agent 结果与文件交接](../D_20261106_1713_persistent-agent-result-handoff/design.md) | F_18 |
| [Persistent Agent 执行日志与续做](../D_20261106_1713_persistent-agent-execution-log-and-resume/design.md) | F_19, F_20 |
| [Persistent Agent 群消息参与判断](../D_20261106_1713_persistent-agent-group-participation/design.md) | F_07 |
| [Persistent Agent 群历史检索与分享确认](../D_20261106_1713_persistent-agent-group-search-and-share/design.md) | F_23, F_25 |

2026-11-06：依据用户“合理拆分、补齐正文并保持代码一致”的授权整理文档范围，明确机制、失败责任和验收条件。此项只确认整理动作的授权，不代表已对本稿逐项设计完成评审；保持 draft，reviewers 为空，不填写批准或交付日期。

### 2026-11-07 生命周期校准

依据用户本次授权，核对[既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md)中的 PA-06、PA-10～PA-12 及 [F_06_window-assembly](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_06_window-assembly.md)、[F_11_window-management](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_11_window-management.md)、[F_12_session-history-search](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_12_session-history-search.md)、[F_17_session-state-record](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_17_session-state-record.md)，仅校准已有专题的管理阶段。窗口组装、会话状态、归档轮转及历史检索均已有实现与组件证据；PA-06 容量验收、PA-10～PA-12 的真实后端、重启和隔离联调仍未关闭。知识导航属于范围外能力，不用其未开放状态替代上述范围内的待验收依据。

实际实施已发生，迁入 active，status 为 in-development；等待验收或交付确认不自动等于 on-hold，本次没有新的暂停决定。原作者、created、历史确认和验证事实保留；不补 approved-date、验收日期或评审人。本次未重跑业务测试，也未重新执行平台验收；2026-11-06 的 draft 记录保留为当日事实，当前阶段以 frontmatter 为准。

### 2026-11-07 按代码实现认定交付

用户明确本次交付标准为“只要代码已经实现就算已经交付”。按本 D 当前 scope 核对第 5 节实现和实际装配、调用路径：ExecutionStateStore/WindowStore、ExecutionWindowAssembler、WindowSwitchManager 和 Session 历史检索均有实现，且已通过 seams、Spec 与执行入口装配。

据此将本 D 认定为代码已交付，迁入 archive，status 为 shipped；替代本节此前因验收或整体交付确认不足而保持开发阶段的管理判断，原判断及其历史依据保留。archived-date 是本次资产归档管理日期，不追溯原始开发完成日，不补 approved-date 或验收日期。真实平台、浏览器、联调和历史验证缺口继续在原 F/计划中维护，不据 shipped 推断已经验收通过；本次未运行业务测试或平台验收。

## 11. 参考与开发交接

| 原实施标识 | 历史设计输入 | 实际实施与证据 |
| --- | --- | --- |
| F_06_window-assembly | [F_06_window-assembly.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_06_window-assembly.md#%E8%83%8C%E6%99%AF) | [F_06 Persistent Agent 按 Execution 组装窗口：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_06_window-assembly.md) |
| F_11_window-management | [F_11_window-management.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_11_window-management.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4) | [F_11 Persistent Agent 上下文窗口管理：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_11_window-management.md) |
| F_12_session-history-search | [F_12_session-history-search.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_12_session-history-search.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4) | [F_12 Persistent Agent Session 历史窗口检索：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_12_session-history-search.md) |
| F_17_session-state-record | [F_17_session-state-record.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_17_session-state-record.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4) | [F_17 Persistent Agent 会话状态记录的加载与保存：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_17_session-state-record.md) |

开发交接以本目标、现行契约、第 5 节权威边界和第 8 节通过条件为依据；需要决策的目标变化先确认。本文不授权功能实现、提交、推送、平台操作或 PR；实际结果和未覆盖范围继续由关联 F 记录。

<!-- 保留原整理稿章节锚点，原范围分拆见第 10 节。 -->
<a id="11-参考与交接"></a>
<a id="persistent-agent-执行上下文与宿主交接设计历史整理稿"></a>


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20261106_1641_jiuwenmate-persistent-agent-host/design.md`
- `../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20261106_1713_jiuwenmate-workspace-and-knowledge/design.md`


<a id="source-scope-persistent-agent-f-06-window-assembly-design"></a>

### 历史原稿适用范围补充

> 2026-11-06 适用范围核对：群背景当前由 group_message 请求分支和可信端口共同决定；knowledge 端口仍拒绝。附件后续演进以原 F 为准，当前说明见所属 D 第 3、5.5 节。


### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_06_window-assembly.md · 背景](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_06_window-assembly.md#%E8%83%8C%E6%99%AF)。
- [F_11_window-management.md · 2. 背景、目标与范围](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_11_window-management.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4)。
- [F_12_session-history-search.md · 2. 背景、目标与范围](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_12_session-history-search.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4)。
- [F_17_session-state-record.md · 2. 背景、目标与范围](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_17_session-state-record.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4)。
