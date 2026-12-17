---
id: D-20261106-1713-persistent-agent-execution-log-and-continuation
type: D
slug: persistent-agent-execution-log-and-continuation
author: henry hu
created: '2026-11-06'
reviewers: []
title: Persistent Agent 执行日志与续做
status: shipped
stage: archive
updated: '2026-11-06'
scope: 包含执行链核对、日志快照、预览和分页、续做背景组装；正式续做放行仍是未满足的入口边界，不在本次开放。
domain: harness
modules:
- persistent-agent
legacy_module_refs:
- openjiuwen/harness/persistent_agent
related:
- D-20261106-1641-persistent-agent-execution-and-context
- D-20261106-1713-persistent-agent-execution-and-confirmation
plan: ../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md
files: []
archived-date: null
legacy_plan: ../../../implementation-records/persistent-agent-development-plan.md
path_topic: persistent-agent-execution-log-and-resume
lifecycle_history:
- date: '2026-11-07'
  action: archive
  basis: 此日记录文档资产的归档管理操作；原始归档日期未载。
related_history:
- date: '2026-11-28'
  action: merge-design-references
  previous:
  - D-20261106-1641-persistent-agent-execution-and-context
  - D-20261106-1713-persistent-agent-execution-and-confirmation
  - jiuwenswarm/D-20261106-1713-jiuwenmate-request-recovery
  basis: 用户授权合并 JiuwenMate D；当前关联指向承接设计，原关联完整保留。
source_path_date: '2026-10-15'
source_path_date_note: 原设计输入摘自 F_19_execution-log-record、F_20_continuation，来源记录日期一致。
related_pending:
- jiuwenswarm/D-20261106-1713-jiuwenmate-request-dispatch-and-control
related_note: 这些专题原稿的身份已核实，待配套专题落地后补正式 related；本次仅保留可独立核验的当前关联。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
source_plan: ../../../development-plans/P_20261025_persistent-agent.md#plan-D-20261106-1713-persistent-agent-execution-log-and-continuation
---

# Persistent Agent 执行日志与续做

## 1. 设计定位与阅读说明

为中断后的任务提供有界、可追溯的事实查证输入，避免凭日志缺口盲目重复有副作用的操作。

本专题以独立目标、职责和验收边界组织 2 个历史实施单元。正文说明机制和通过条件；附件保存原方案输入，F 保存实际实施、真实确认、验证结果及偏差。本文为历史方案的补整理资产，生命周期按第 10 节的既有实施与交付依据校准；不追认缺失的历史审批或验收。

## 2. 背景、目标与范围

### 2.1 背景与问题

执行中断后，旧日志可以帮助查证事实，却不能直接证明工具未执行或提供精确恢复点。日志快照与续做背景在此共享追溯边界；组件路径和当前拒绝正式续做的入口分别说明。

### 2.2 范围与非目标

包含执行链核对、日志快照、预览和分页、续做背景组装；正式续做放行仍是未满足的入口边界，不在本次开放。

本次拆分不更改运行代码、持久化结构或公开 API，也不追认真实平台或生产部署已经完成联合验收。原 PA/JM 验收编号和证据继续从相关 F 与附件定位。

## 3. 设计约束、假设与待决问题

- 模块依据：[概览](../../../architecture/harness/persistent-agent/overview.md)、[架构](../../../architecture/harness/persistent-agent/architecture.md)。以已核实代码和当前 S 校准设计，不用旧方案覆盖现行接口。
- 现行契约：[S_05_confirmation-and-continuation](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_05_confirmation-and-continuation.md)、[S_02_events-and-result-handoff](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_02_events-and-result-handoff.md)；正文不复制第二套字段定义。
- 第 5 节源码映射和下表是设计输入，不是本次运行测试报告；所有原执行结果仍在 F，未知环境与平台条件不能由替身结果补齐。

| 实施单元 | 当前代码输入 | 适用边界 |
| --- | --- | --- |
| [F_19](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_19_execution-log-record.md) | read_snapshot、preview 与 ExecutionRecordTool 提供绑定执行日志的有界读取和分页入口。 | 日志用于查证历史事实，不作为新的执行指令，也不能以日志缺失推断外部副作用没有发生。 |
| [F_20](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md) | 追溯、续做背景与 continued_query 等组件已存在；正式入口调用的 continuation_support 仍抛未接入错误。 | 必须标为组件已实现、正式续做尚未开放；不能沿用历史组件通过数宣布业务闭环完成。 |

## 4. 总体方案与设计取舍

### 4.1 机制与责任

宿主提交端口提供同一 Request/Session 的执行关系与日志，Core 先核对 recovery_ref 再读取有界快照。预览和 read_execution_record 使用同一份快照，标注缺口与截断，内容只作为历史事实。组件可清理过期等待、保留最新窗口并追加原任务与续做信息；正式 execute 进入这些路径前仍调用 continuation_support，当前该函数显式拒绝。

### 4.2 选择、依据与代价

以下整理现有代码和历史方案体现的取舍，不声称本次重新评估或批准了新的候选。原文中真实讨论过的替代方案保留在附件；未记录的候选不补造。

1. 以事实查证和模型判断续做，不承诺程序恢复到精确执行位置；避免把旧 Checkpoint 设计强加到当前任务。
2. 固定快照使预览与分页一致，但后续迟到日志不自动改变本次已经采用的视图。
3. 日志缺失不等于操作未发生，增加查证成本但防止重复外部写操作。

### 4.3 正常链路与完成条件

1. 宿主确认前一执行已退出，核对遗留日志、终态和控制事实，再决定是否登记续做。
2. Core 验证 recovery_ref 和执行链归属，限制追溯范围，对不可读部分保留未知。
3. 按同一快照提供预览和分页，区分普通日志缺口、已完成工具与只有意图的调用。
4. 若将来满足正式入口开放条件，才允许沿用原 Request/Spec 继续；当前带 recovery_ref 的正式调用仍拒绝。

## 5. 详细设计

### 5.1 数据、身份与状态权威

recovery_ref 指向同一 Request 内待接续的 Execution；ExecutionLink 是宿主保存的关系，不能从可缺失普通事件推断。LogSnapshot、游标与字段裁剪只描述读取视图，不构成权限或副作用回执。

### 5.2 错误、失败与副作用

跨请求关系、错误归属或不支持的续做配置应拒绝；读取失败、链断裂和到达上限都显示未知。主动停止、取消或已有终态不能因日志读取失败自动重新派发。只记录了写意图时先查外部结果，查不清不能直接重做。

### 5.3 并发、顺序与提交边界

宿主确保旧执行实际退出后才允许新执行接管，不以超时推定退出。最新 Session 状态不回退到旧 Request 窗口；跨 Request 期间的窗口变化必须保留。快照是一次执行的视图，不能宣称覆盖之后发生的外部变化。

### 5.4 代码职责与接口定位

下表只列当前实际存在的职责入口，详细签名和字段以链接代码为准；不把计划文件填成已有实现。

| 源码 | 当前职责入口 | 对应实施单元 |
| --- | --- | --- |
| [openjiuwen/harness/persistent_agent/execution/execution_log.py](../../../../../openjiuwen/harness/persistent_agent/execution/execution_log.py) | LogSnapshot、read_snapshot、header、record_lines | F_19 |
| [openjiuwen/harness/persistent_agent/execution/record_tool.py](../../../../../openjiuwen/harness/persistent_agent/execution/record_tool.py) | PageError、page、ExecutionRecordTool、ExecutionRecordRail | F_19 |
| [openjiuwen/harness/persistent_agent/execution/continuation.py](../../../../../openjiuwen/harness/persistent_agent/execution/continuation.py) | require_recovery_ref、clear_stale_scene、continuation_background、continued_query | F_20 |
| [openjiuwen/harness/persistent_agent/execution/seams.py](../../../../../openjiuwen/harness/persistent_agent/execution/seams.py) | session_state_store、window_assembler、continuation_support、group_message_reader | F_20 |
| [openjiuwen/harness/persistent_agent/execution/entries.py](../../../../../openjiuwen/harness/persistent_agent/execution/entries.py) | redact_arguments、execute_persistent_request、resume_persistent_request、abort_persistent_request | F_20 |

### 5.5 附件与原决定的适用范围

- F_19 / F_20 附件保留日志快照、追溯和续做背景设计；组件可单独验证。
- 正式 execute 当前在 continuation_support 拒绝 recovery_ref 续做，第 8 节正式入口用例必须观察拒绝，不得使用组件替身宣称已放行。

附件按原 F 的来源保存历史目标、约束、备选和预期场景，可能包含已被后续修订替代的决定。与当前接口不符时先读本专题的代码输入和相应 F 的演进记录；不能因文件在 proposals 中就重新采用旧草案。

## 6. 影响面与实施设计

### 6.1 独立实施与验证单元

| 实施单元 | 实施记录与独立边界 | 现有回归入口 |
| --- | --- | --- |
| F_19 | [F_19 Persistent Agent 执行日志的读取与整理：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_19_execution-log-record.md) | [test_execution_log.py](../../../../../tests/unit_tests/harness/persistent_agent/test_execution_log.py)、[test_record_tool.py](../../../../../tests/unit_tests/harness/persistent_agent/test_record_tool.py) |
| F_20 | [F_20 Persistent Agent 崩溃续做与非确认暂停后继续：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md) | [test_continuation.py](../../../../../tests/unit_tests/harness/persistent_agent/test_continuation.py) |

最低开发前置是取得本专题实际消费的已有 DTO、可信上下文、配置或端口，可用可控时钟、存储和平台替身独立验证本职责。真实模型、应用凭据或平台条件只在相应联合验收中要求；不把所有关联专题互相列为必须等待的开工条件。

协作与契约阅读入口：[Persistent Agent 上下文、窗口与会话历史](../D_20261106_1641_persistent-agent-execution-context/design.md)、[Persistent Agent 执行入口与原生确认恢复](../D_20261106_1713_persistent-agent-execution-and-confirmation/design.md)、JiuwenMate 遗留请求结清与恢复调度（原入口待配套交付）。跨仓契约在其归属仓维护，不把对端内部机制复制成另一份相同方案。

### 6.2 文档与交付同步

进度、负责人和原验收编号由 [既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md) 维护。本次仅调整 D/F/附件归属和导航；后续实现若改变目标或关键契约须重新确认，实际执行与偏差归 F，契约变化再同步相应 S。

## 7. 兼容与迁移

保留原执行链、日志 DTO、分页与当前拒绝门禁。组件接口存在和历史通过数不构成开放依据；未来放行要核对 Core 接缝、宿主路由、状态持久化及依赖版本。

文件迁移保留 F 的稳定 id、原作者、日期、历史验证和未知关联；附件 source_id、作者与原设计正文保留，路径和所属专题链接随迁移更新。不安装新钩子、不更改部署配置或进行数据迁移。

## 8. 验证设计与通过条件

下表汇总本专题可独立检查的场景，不替代附件和开发计划中的原 PA/JM 编号，也不登记新的通过结果。回归入口见第 6 节；执行版本、命令、失败和真实环境证据只写入对应 F。

| 场景 | 准备与操作 | 通过条件 |
| --- | --- | --- |
| 正常查证 | 用同 Session/Request 的多次 Execution 和有界日志快照请求预览、分页。 | 两种读取使用同一快照，来源、缺口和截断可见，不能越过身份或追溯限制。 |
| 不确定副作用 | 构造只有意图无完成、缺终态、关系断裂以及迟到普通日志。 | 明确未知且不自动重复写；已有终态或主动控制事实不被覆盖。 |
| 当前正式门禁 | 通过真实 execute 入口传入合法 recovery_ref 与组件替身。 | 当前仍在 continuation_support 明确拒绝；组件用例不能当作业务放行验收。 |

并发、超时和故障场景需控制实际执行顺序并独立观察最终状态或副作用；仅看到返回文案、快照或队列接受不足以判定通过。涉及真实平台、模型、生产存储与部署依赖时，组件验证与真实联调分别记录，不能相互替代。

## 9. 设计风险与已知限制

未提供安全的进程卡死自动接管或精确业务恢复；真实存储及宿主跨重启恢复必须单独验证。

原 F 中已经发现的缺陷、未实现项和验证缺口继续在原处维护；本稿只明确本目标成立的前提和边界。若前提或外部协议变化，先核对对应接口和真实消费者，不由文档整理自动扩大能力范围。

## 10. 按日期记录的评审与设计修订

本专题从 [D-20261106-1641-persistent-agent-execution-and-context](../D_20261106_1641_persistent-agent-execution-context/design.md) 原归并范围拆出，继承本页列明的 F 与原设计输入；这项文档关系不表示原阶段已经存在本 D，也不替代 F 中的真实审批或验证事实。

2026-11-06：依据用户“合理拆分、补齐正文并保持代码一致”的授权整理文档范围，明确机制、失败责任和验收条件。此项只确认整理动作的授权，不代表已对本稿逐项设计完成评审；保持 draft，reviewers 为空，不填写批准或交付日期。

### 2026-11-07 生命周期校准

依据用户本次授权，核对[既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md)中的 PA-17、PA-18 及 [F_19_execution-log-record](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_19_execution-log-record.md)、[F_20_continuation](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md)，仅校准已有专题的管理阶段。日志快照、分页与续做背景已有组件证据；F_19 仍明确整体容量验收未关闭，F_20 保留续做与窗口协作及宿主验证缺口，未找到本专题整体交付确认。正式续做放行已明确不在本次范围，不单凭 continuation_support 拒绝就判定本 D 未完成。

实际实施已发生，迁入 active，status 为 in-development；等待验收或交付确认不自动等于 on-hold，本次没有新的暂停决定。原作者、created、历史确认和验证事实保留；不补 approved-date、验收日期或评审人。本次未重跑业务测试，也未重新执行平台验收；2026-11-06 的 draft 记录保留为当日事实，当前阶段以 frontmatter 为准。

### 2026-11-07 按代码实现认定交付

用户明确本次交付标准为“只要代码已经实现就算已经交付”。按本 D 当前 scope 核对第 5 节实现和实际装配、调用路径：执行链核对、日志快照、预览、分页工具和续做背景组件均有实现；正式 continuation 放行明确不在本 D 当前范围内。

据此将本 D 认定为代码已交付，迁入 archive，status 为 shipped；替代本节此前因验收或整体交付确认不足而保持开发阶段的管理判断，原判断及其历史依据保留。archived-date 是本次资产归档管理日期，不追溯原始开发完成日，不补 approved-date 或验收日期。真实平台、浏览器、联调和历史验证缺口继续在原 F/计划中维护，不据 shipped 推断已经验收通过；本次未运行业务测试或平台验收。

## 11. 参考与开发交接

| 原实施标识 | 历史设计输入 | 实际实施与证据 |
| --- | --- | --- |
| F_19_execution-log-record | [F_19_execution-log-record.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_19_execution-log-record.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4) | [F_19 Persistent Agent 执行日志的读取与整理：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_19_execution-log-record.md) |
| F_20_continuation | [F_20_continuation.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4) | [F_20 Persistent Agent 崩溃续做与非确认暂停后继续：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md) |

开发交接以本目标、现行契约、第 5 节权威边界和第 8 节通过条件为依据；需要决策的目标变化先确认。本文不授权功能实现、提交、推送、平台操作或 PR；实际结果和未覆盖范围继续由关联 F 记录。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20261106_1713_jiuwenmate-request-recovery/design.md`


<a id="source-scope-persistent-agent-f-20-continuation-design"></a>

### 历史原稿适用范围补充

> 2026-11-06 适用范围核对：此处保存组件设计与预期，不代表正式入口可续做；当前 continuation_support 仍拒绝 recovery_ref。正式门禁与组件验收的区别见所属 D 第 5.5、8 节。


### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_19_execution-log-record.md · 2. 背景、目标与范围](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_19_execution-log-record.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4)。
- [F_20_continuation.md · 2. 背景、目标与范围](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4)。
