---
id: D-20261106-1713-persistent-agent-execution-and-confirmation
type: D
slug: persistent-agent-execution-and-confirmation
author: henry hu
created: '2026-11-06'
reviewers: []
title: Persistent Agent 执行入口与原生确认恢复
status: shipped
stage: archive
updated: '2026-11-06'
scope: 包含 execute/resume/abort、原生中断适配、执行前检查及结束顺序；不开放崩溃续做，不代替宿主审批身份和路由。
domain: harness
modules:
- persistent-agent
legacy_module_refs:
- openjiuwen/harness/persistent_agent
related:
- D-20261106-1713-persistent-agent-construction-and-isolation
- D-20261106-1641-persistent-agent-execution-and-context
- D-20261106-1713-persistent-agent-output-and-file-handoff
plan: ../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md
files: []
archived-date: null
legacy_plan: ../../../implementation-records/persistent-agent-development-plan.md
lifecycle_history:
- date: '2026-11-07'
  action: archive
  basis: 此日记录文档资产的归档管理操作；原始归档日期未载。
path_topic: persistent-agent-execution-and-confirmation
source_path_date: null
source_path_date_note: 原设计输入 F_05_execution-entries、F_24_permission-confirmation 未提供唯一原日期。
related_pending:
- jiuwenswarm/D-20261106-1713-jiuwenmate-request-dispatch-and-control
- jiuwenswarm/D-20261106-1713-jiuwenmate-employee-permissions-and-approvals
related_note: 这些专题原稿的身份已核实，待配套专题落地后补正式 related；本次仅保留可独立核验的当前关联。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
source_plan: ../../../development-plans/P_20261025_persistent-agent.md#plan-D-20261106-1713-persistent-agent-execution-and-confirmation
---

# Persistent Agent 执行入口与原生确认恢复

## 1. 设计定位与阅读说明

让新请求、正常确认回复与停止/取消通过统一的正式入口执行，保持原 Request、Spec、精确工具调用和最终结果之间的因果关系。

本专题以独立目标、职责和验收边界组织 2 个历史实施单元。正文说明机制和通过条件；附件保存原方案输入，F 保存实际实施、真实确认、验证结果及偏差。本文为历史方案的补整理资产，生命周期按第 10 节的既有实施与交付依据校准；不追认缺失的历史审批或验收。

## 2. 背景、目标与范围

### 2.1 背景与问题

同一个请求既可能首次执行，也可能因原生工具确认而暂停后恢复，还可能与停止或取消竞争。三种入口必须沿用相同归属和结局截止，不能把确认恢复与 recovery_ref 非确认续做混为一条路径。

### 2.2 范围与非目标

包含 execute/resume/abort、原生中断适配、执行前检查及结束顺序；不开放崩溃续做，不代替宿主审批身份和路由。

本次拆分不更改运行代码、持久化结构或公开 API，也不追认真实平台或生产部署已经完成联合验收。原 PA/JM 验收编号和证据继续从相关 F 与附件定位。

## 3. 设计约束、假设与待决问题

- 模块依据：[概览](../../../architecture/harness/persistent-agent/overview.md)、[架构](../../../architecture/harness/persistent-agent/architecture.md)。以已核实代码和当前 S 校准设计，不用旧方案覆盖现行接口。
- 现行契约：[S_01_public-api-and-execution](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_01_public-api-and-execution.md)、[S_05_confirmation-and-continuation](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_05_confirmation-and-continuation.md)；正文不复制第二套字段定义。
- 第 5 节源码映射和下表是设计输入，不是本次运行测试报告；所有原执行结果仍在 F，未知环境与平台条件不能由替身结果补齐。

| 实施单元 | 当前代码输入 | 适用边界 |
| --- | --- | --- |
| [F_05](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_05_execution-entries.md) | 正式入口包括 execute_persistent_request、resume_persistent_request 和 abort_persistent_request；确认恢复已有 native_reply_adapter。 | 入口仍要求 NoopCheckpointer、单轮模式并拒绝子代理；continuation_support 仍显式拒绝正式续做。 |
| [F_24](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_24_permission-confirmation.md) | native_reply_adapter 将 PermissionResponse 或 AnswerResponse 转成原生 ConfirmPayload 或 AskUserPayload，并由确认恢复入口消费。 | Core 适配不代替宿主的审批身份、路由、持久化和重启验收，也不能提升原请求权限。 |

## 4. 总体方案与设计取舍

### 4.1 机制与责任

execute_persistent_request 先验证单轮模式、NoopCheckpointer、请求及归属，再启动事件、加载状态、组装窗口并运行绑定 Agent。resume_persistent_request 使用已保存中断现场和 ConfirmReply，经 native_reply_adapter 将 PermissionResponse/AnswerResponse 转回原生输入。ExecutionControl 接收第一个停止原因，结局锁定后不接受迟到控制；收尾交出候选、整理和保存状态，再记账 paused/final。

### 4.2 选择、依据与代价

以下整理现有代码和历史方案体现的取舍，不声称本次重新评估或批准了新的候选。原文中真实讨论过的替代方案保留在附件；未记录的候选不补造。

1. 用原生中断状态恢复，避免为审批重跑整段任务；代价是回复必须严格匹配保存现场。
2. 入口拒绝不支持模式而不静默关闭配置，保护已发布 Spec 的含义。
3. 候选交出、状态保存和记账顺序明确，但不同宿主端口之间不构成分布式原子事务。

### 4.3 正常链路与完成条件

1. 新任务验证模式、身份与输入；群消息先进行参与判断，忽略的任务不进入普通执行链。
2. 启动后加载最新会话状态，组装本次输入；禁止在部分组装结果上调用模型。
3. 等待确认时保存精确中断现场；恢复时核对回复与原调用并走原生 ConfirmPayload/AskUserPayload。
4. 结束时以已锁定结局交出候选和保存状态，停止/取消不能被正常迟到回复覆盖。

## 5. 详细设计

### 5.1 数据、身份与状态权威

RequestInput 和 ConfirmReply 是入口数据，PermissionResponse 的选择与 AnswerResponse 的答案映射为原生 Payload；ExecutionControl 的 fatal、abort_reason 与 outcome_locked 是运行时信号，不能当成宿主持久化事实。

通用 `Session` 和 `create_agent_session` 支持可选 checkpointer 注入。显式注入时，`pre_run` 和 `commit` 使用注入的实现。默认路径中，`pre_run` 在执行时取得全局实现，`commit` 使用构造时取得的实现。Persistent 宿主为每次 Execution 创建新的运行时 Session 并注入 `NoopCheckpointer`，Core 在执行和确认恢复入口校验该配置。Session 生命周期照常运行，空实现仅跳过 checkpointer 的状态恢复与写入，当前 Session 状态仍可读写。跨 Execution 的窗口状态由 `WindowStore` 管理。 [通用 Session](../../../../../openjiuwen/core/session/agent.py) · [Persistent 执行入口](../../../../../openjiuwen/harness/persistent_agent/execution/entries.py) · [F_07 Session 级 checkpointer 注入](../../../features/harness/F_07_session-checkpointer-injection.md#背景与决策)

### 5.2 错误、失败与副作用

输入错误、非 NoopCheckpointer、task-loop 或子代理配置必须拒绝；状态加载或组装失败不能降级为空窗继续。正常确认与 recovery_ref 续做分开：当前 continuation_support 仍拒绝后者。审批超时、拒绝和缺少答案保留实际语义，不能升级原请求权限。

### 5.3 并发、顺序与提交边界

宿主先保证同一 Session 一个执行者，Core 再校验绑定。控制与结果竞争以 lock_outcome 为截止；清理不能与未退出的原生调用并行。审批恢复沿用原 Request 和配置，不把新发布版本混入旧请求。

### 5.4 代码职责与接口定位

下表只列当前实际存在的职责入口，详细签名和字段以链接代码为准；不把计划文件填成已有实现。

| 源码 | 当前职责入口 | 对应实施单元 |
| --- | --- | --- |
| [openjiuwen/harness/persistent_agent/execution/entries.py](../../../../../openjiuwen/harness/persistent_agent/execution/entries.py) | redact_arguments、execute_persistent_request、resume_persistent_request、abort_persistent_request | F_05, F_24 |
| [openjiuwen/harness/persistent_agent/execution/seams.py](../../../../../openjiuwen/harness/persistent_agent/execution/seams.py) | session_state_store、window_assembler、continuation_support、group_message_reader | F_05, F_24 |
| [openjiuwen/harness/persistent_agent/schema/request.py](../../../../../openjiuwen/harness/persistent_agent/schema/request.py) | DirectMessageSource、RequestInput、PermissionResponse、AnswerResponse | F_24 |

### 5.5 附件与原决定的适用范围

附件按原 F 的来源保存历史目标、约束、备选和预期场景，可能包含已被后续修订替代的决定。与当前接口不符时先读本专题的代码输入和相应 F 的演进记录；不能因文件在 proposals 中就重新采用旧草案。

## 6. 影响面与实施设计

### 6.1 独立实施与验证单元

| 实施单元 | 实施记录与独立边界 | 现有回归入口 |
| --- | --- | --- |
| F_05 | [F_05 Persistent Agent 执行、确认恢复与控制入口：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_05_execution-entries.md) | [test_entries.py](../../../../../tests/unit_tests/harness/persistent_agent/test_entries.py)、[test_request.py](../../../../../tests/unit_tests/harness/persistent_agent/test_request.py) |
| F_24 | [F_24 Persistent Agent 员工权限与确认恢复：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_24_permission-confirmation.md) | [test_request.py](../../../../../tests/unit_tests/harness/persistent_agent/test_request.py)、[test_entries.py](../../../../../tests/unit_tests/harness/persistent_agent/test_entries.py) |

最低开发前置是取得本专题实际消费的已有 DTO、可信上下文、配置或端口，可用可控时钟、存储和平台替身独立验证本职责。真实模型、应用凭据或平台条件只在相应联合验收中要求；不把所有关联专题互相列为必须等待的开工条件。

协作与契约阅读入口：[Persistent Agent 构造、协议与调用隔离](../D_20261106_1713_persistent-agent-construction-and-isolation/design.md)、[Persistent Agent 上下文、窗口与会话历史](../D_20261106_1641_persistent-agent-execution-context/design.md)、[Persistent Agent 结果与文件交接](../D_20261106_1713_persistent-agent-result-handoff/design.md)、JiuwenMate 请求受理、会话调度与执行控制（原入口待配套交付）、JiuwenMate 员工权限模式与工具审批（原入口待配套交付）。跨仓契约在其归属仓维护，不把对端内部机制复制成另一份相同方案。

### 6.2 文档与交付同步

进度、负责人和原验收编号由 [既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md) 维护。本次仅调整 D/F/附件归属和导航；后续实现若改变目标或关键契约须重新确认，实际执行与偏差归 F，契约变化再同步相应 S。

## 7. 兼容与迁移

保留原有三入口和确认 DTO；新增专题不改变中断编码、默认模式或任务结局。宿主身份验证仍在宿主，Core 只消费已验证的回复与原现场。

文件迁移保留 F 的稳定 id、原作者、日期、历史验证和未知关联；附件 source_id、作者与原设计正文保留，路径和所属专题链接随迁移更新。不安装新钩子、不更改部署配置或进行数据迁移。

## 8. 验证设计与通过条件

下表汇总本专题可独立检查的场景，不替代附件和开发计划中的原 PA/JM 编号，也不登记新的通过结果。回归入口见第 6 节；执行版本、命令、失败和真实环境证据只写入对应 F。

| 场景 | 准备与操作 | 通过条件 |
| --- | --- | --- |
| 单轮正常执行 | 注入有效 Spec、Session、状态和宿主替身调用正式入口。 | 事件、候选、状态和终态符合既有顺序，返回结果可追溯到本次 Request。 |
| 确认恢复 | 构造多调用等待现场，分别传入批准、拒绝、超时和错误调用标识。 | 只恢复匹配现场，保留拒绝/超时含义，错误回复不执行工具。 |
| 停止与门禁 | 交错控制和原生返回，并传入 task-loop、子代理或 recovery_ref。 | 截止前控制生效且完成清理；不支持模式和正式续做仍明确拒绝。 |

并发、超时和故障场景需控制实际执行顺序并独立观察最终状态或副作用；仅看到返回文案、快照或队列接受不足以判定通过。涉及真实平台、模型、生产存储与部署依赖时，组件验证与真实联调分别记录，不能相互替代。

## 9. 设计风险与已知限制

组件或宿主审批记录存在不代表真实 IM 身份、重启恢复或业务投递已经联合验收。

原 F 中已经发现的缺陷、未实现项和验证缺口继续在原处维护；本稿只明确本目标成立的前提和边界。若前提或外部协议变化，先核对对应接口和真实消费者，不由文档整理自动扩大能力范围。

## 10. 按日期记录的评审与设计修订

本专题从 [D-20261106-1641-persistent-agent-execution-and-context](../D_20261106_1641_persistent-agent-execution-context/design.md) 原归并范围拆出，继承本页列明的 F 与原设计输入；这项文档关系不表示原阶段已经存在本 D，也不替代 F 中的真实审批或验证事实。

2026-11-06：依据用户“合理拆分、补齐正文并保持代码一致”的授权整理文档范围，明确机制、失败责任和验收条件。此项只确认整理动作的授权，不代表已对本稿逐项设计完成评审；保持 draft，reviewers 为空，不填写批准或交付日期。

### 2026-11-07 生命周期校准

依据用户本次授权，核对[既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md)中的 PA-05、PA-09 及 [F_05_execution-entries](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_05_execution-entries.md)、[F_24_permission-confirmation](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_24_permission-confirmation.md)，仅校准已有专题的管理阶段。PA-05 已有完成记录，F_24 对应的 PA-09 仍在进行中；员工权限与确认恢复的真实宿主身份、投递及重启验收尚未关闭，不能把已完成的入口子范围替代整份 D 的交付确认。

实际实施已发生，迁入 active，status 为 in-development；等待验收或交付确认不自动等于 on-hold，本次没有新的暂停决定。原作者、created、历史确认和验证事实保留；不补 approved-date、验收日期或评审人。本次未重跑业务测试，也未重新执行平台验收；2026-11-06 的 draft 记录保留为当日事实，当前阶段以 frontmatter 为准。

### 2026-11-07 按代码实现认定交付

用户明确本次交付标准为“只要代码已经实现就算已经交付”。按本 D 当前 scope 核对第 5 节实现和实际装配、调用路径：execute/resume/abort 三入口及 native_reply_adapter 均有实现；权限回复、答案回复、停止取消与原现场恢复已接入正式执行路径。

据此将本 D 认定为代码已交付，迁入 archive，status 为 shipped；替代本节此前因验收或整体交付确认不足而保持开发阶段的管理判断，原判断及其历史依据保留。archived-date 是本次资产归档管理日期，不追溯原始开发完成日，不补 approved-date 或验收日期。真实平台、浏览器、联调和历史验证缺口继续在原 F/计划中维护，不据 shipped 推断已经验收通过；本次未运行业务测试或平台验收。

## 11. 参考与开发交接

| 原实施标识 | 历史设计输入 | 实际实施与证据 |
| --- | --- | --- |
| F_05_execution-entries | [F_05_execution-entries.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_05_execution-entries.md#2-%E7%89%B9%E6%80%A7%E5%AE%9A%E4%B9%89%E4%B8%8E%E8%AE%BE%E8%AE%A1) | [F_05 Persistent Agent 执行、确认恢复与控制入口：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_05_execution-entries.md) |
| F_24_permission-confirmation | [F_24_permission-confirmation.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_24_permission-confirmation.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4) | [F_24 Persistent Agent 员工权限与确认恢复：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_24_permission-confirmation.md) |

开发交接以本目标、现行契约、第 5 节权威边界和第 8 节通过条件为依据；需要决策的目标变化先确认。本文不授权功能实现、提交、推送、平台操作或 PR；实际结果和未覆盖范围继续由关联 F 记录。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20261106_1713_jiuwenmate-request-dispatch-and-control/design.md`
- `../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20261106_1713_jiuwenmate-permissions-and-approvals/design.md`


### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_05_execution-entries.md · 2. 特性定义与设计](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_05_execution-entries.md#2-%E7%89%B9%E6%80%A7%E5%AE%9A%E4%B9%89%E4%B8%8E%E8%AE%BE%E8%AE%A1)。
- [F_24_permission-confirmation.md · 2. 背景、目标与范围](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_24_permission-confirmation.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4)。
