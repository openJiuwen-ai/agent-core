---
id: D-20261106-1713-persistent-agent-construction-and-isolation
type: D
slug: persistent-agent-construction-and-isolation
author: henry hu
created: '2026-11-06'
reviewers: []
title: Persistent Agent 构造、协议与调用隔离
status: shipped
stage: archive
updated: '2026-11-06'
scope: 包含扁平 Spec、指纹、执行上下文、类型化协议、构造校验、绑定占用与原生流清理；不定义宿主排队、业务终态或完整执行模式。
domain: harness
modules:
- persistent-agent
legacy_module_refs:
- openjiuwen/harness/persistent_agent
related:
- D-20261106-1713-persistent-agent-execution-and-confirmation
- jiuwenswarm/D-20261106-1713-jiuwenmate-request-dispatch-and-control
- D-20261106-1641-persistent-agent-execution-and-context
plan: ../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md
files: []
archived-date: null
legacy_plan: ../../../implementation-records/persistent-agent-development-plan.md
lifecycle_history:
- date: '2026-11-07'
  action: archive
  basis: 此日记录文档资产的归档管理操作；原始归档日期未载。
related_history:
- date: '2026-11-30'
  action: merge-design-references
  previous:
  - D-20261106-1713-persistent-agent-execution-and-confirmation
  - jiuwenswarm/D-20261106-1641-jiuwenmate-persistent-agent-host-integration
  - D-20261106-1641-persistent-agent-execution-and-context
  basis: 宿主契约合并到请求执行运行时，当前关联改指承接 D，原 related 列表完整保留。
path_topic: persistent-agent-construction-and-isolation
source_path_date: null
source_path_date_note: 原设计输入 F_01_spec-and-deep-agent-construction、F_02_execution-protocol、F_03_invocation-binding-and-isolation、F_04_contract-convergence
  未提供唯一原日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
source_plan: ../../../development-plans/P_20261025_persistent-agent.md#plan-D-20261106-1713-persistent-agent-construction-and-isolation
---

# Persistent Agent 构造、协议与调用隔离

## 1. 设计定位与阅读说明

在宿主给定的身份、Session 和端口上构造一次可追溯的原生 DeepAgent 调用，阻止共享有状态工具、配置漂移及跨执行归属混用。

本专题以独立目标、职责和验收边界组织 4 个历史实施单元。正文说明机制和通过条件；附件保存原方案输入，F 保存实际实施、真实确认、验证结果及偏差。本文为历史方案的补整理资产，生命周期按第 10 节的既有实施与交付依据校准；不追认缺失的历史审批或验收。

## 2. 背景、目标与范围

### 2.1 背景与问题

宿主在不同 Execution 中复用原生 Agent 构造入口时，可变 Spec、Session 归属和有状态工具实例都可能被误复用。需要先固定构造声明，再限定一次调用的占用与清理范围；正式执行和业务调度由相邻专题负责。

### 2.2 范围与非目标

包含扁平 Spec、指纹、执行上下文、类型化协议、构造校验、绑定占用与原生流清理；不定义宿主排队、业务终态或完整执行模式。

本次拆分不更改运行代码、持久化结构或公开 API，也不追认真实平台或生产部署已经完成联合验收。原 PA/JM 验收编号和证据继续从相关 F 与附件定位。

## 3. 设计约束、假设与待决问题

- 模块依据：[概览](../../../architecture/harness/persistent-agent/overview.md)、[架构](../../../architecture/harness/persistent-agent/architecture.md)。以已核实代码和当前 S 校准设计，不用旧方案覆盖现行接口。
- 现行契约：[S_07_construction-and-binding](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_07_construction-and-binding.md)、[S_02_events-and-result-handoff](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_02_events-and-result-handoff.md)；正文不复制第二套字段定义。
- 第 5 节源码映射和下表是设计输入，不是本次运行测试报告；所有原执行结果仍在 F，未知环境与平台条件不能由替身结果补齐。

| 实施单元 | 当前代码输入 | 适用边界 |
| --- | --- | --- |
| [F_01](../../../feature-impl/F_20261012_persistent-agent-construction-and-isolation_spec-and-deep-agent-construction.md) | 构造入口 create_persistent_agent 复用原生 DeepAgent；Spec 经 JSON 快照校验后绑定本次调用。 | 构造成功不等于正式执行、真实模型或宿主闭环验收通过。 |
| [F_02](../../../feature-impl/F_20260929_persistent-agent-construction-and-isolation_execution-protocol.md) | AgentEvent、PersistentPorts 和类型化端口结果定义执行侧事件与宿主交接契约。 | 协议模型与组件测试不证明宿主持久化、投递或真实渠道已贯通。 |
| [F_03](../../../feature-impl/F_20260929_persistent-agent-construction-and-isolation_invocation-binding-and-isolation.md) | InvocationState、invocation_scope 与 NativeStreamTaskLifecycle 承担调用绑定、隔离及原生流收尾。 | 单轮调用隔离不能推广为 task-loop、子代理或外部进程的全链路收敛。 |
| [F_04](../../../feature-impl/F_20261007_persistent-agent-construction-and-isolation_contract-convergence.md) | 当前执行归属和端口契约由 ExecutionContext、PersistentPorts 与 AgentEvent 定义。 | 历史事件或端口方案须以这些类型及后续实施修订为准，不能恢复已移除的契约。 |

## 4. 总体方案与设计取舍

### 4.1 机制与责任

宿主准备 PersistentAgentSpec 与 PersistentBuildContext；构造入口先做 JSON 快照重校验并核对 Session、Execution 与端口，再 claim 本次构造。DeepAgentSpec.build 复用原生组装，按 owner 注册有状态工具。绑定保存调用时要复核的身份与配置声明，实际 invoke/stream 在 invocation_scope 中占用；abort 和 close 必须等待本实例的原生流收尾，不能用全局任务扫描代替所有权。

### 4.2 选择、依据与代价

以下整理现有代码和历史方案体现的取舍，不声称本次重新评估或批准了新的候选。原文中真实讨论过的替代方案保留在附件；未记录的候选不补造。

1. 复用原生 DeepAgent 与 Spec 组装，避免维护第二个模型循环；因此必须遵守原生资源注册和回调生命周期。
2. 先快照后构造能发现可变配置漂移，但指纹只覆盖声明，不证明宿主身份或外部对象可信。
3. 原生流接缝按实例启用；普通 DeepAgent 默认行为保持，不能靠 monkey-patch 或枚举全局任务获得隔离。

### 4.3 正常链路与完成条件

1. 校验 Spec、预置 Workspace、执行归属和工具共享条件，失败时不开始模型调用。
2. 构造上下文只认领一次，派生给原生构造器，注册资源归属绑定 owner。
3. 构造后再次核对 provider 未改变上下文，并捕获 InvocationState。
4. 调用期间排他占用绑定，执行前后复核归属；退出时等待本绑定登记的生产者和 Session 收尾。

## 5. 详细设计

### 5.1 数据、身份与状态权威

Spec 指纹、ExecutionContext、InvocationRef 和构造绑定承担不同职责：指纹证明配置声明一致，可信宿主决定身份，绑定核对对象同一性和占用。DTO 校验约束字段，不代表队列或数据库已完成提交。

### 5.2 错误、失败与副作用

上下文重复使用、身份不符、工作空间未预置或共享有状态 ToolCard 应在模型调用前拒绝。构造中途失败只清理由本 owner 登记的工具。取消、abort 与 close 竞争时，以实际生产者退出和收尾为依据，不把取消请求当成已经停止。

### 5.3 并发、顺序与提交边界

同一绑定不允许并发重入；不同实例的工具 owner 和流管理器隔离。取消不得在 Session commit 已进入 finalization 后再次破坏其收尾；外部进程是否退出不由这个接缝保证。

通用 DeepAgent 的 `stream_task_lifecycle` 默认是 `None`。Persistent 构造时注入实例级管理器，DeepAgent 在单轮流中把它传给 ReAct，由 ReAct 登记本轮原生模型生产者。流关闭或取消会等待这些生产者退出，已进入收尾的生产者只等待完成。`abort` 请求停止并等待已登记的生产者，调用占用由 `stream_bound` 退出时释放。关联范围限于本绑定的单轮流及其原生收尾。 [DeepAgent 单轮流](../../../../../openjiuwen/harness/deep_agent.py) · [Persistent 调用绑定](../../../../../openjiuwen/harness/persistent_agent/execution/binding.py) · [Harness F_06 可选流式后台任务生命周期](../../../feature-impl/F_20260928_persistent-agent-construction-and-isolation_opt-in-stream-task-lifecycle.md#背景与决策)

### 5.4 代码职责与接口定位

下表只列当前实际存在的职责入口，详细签名和字段以链接代码为准；不把计划文件填成已有实现。

| 源码 | 当前职责入口 | 对应实施单元 |
| --- | --- | --- |
| [openjiuwen/harness/persistent_agent/factory.py](../../../../../openjiuwen/harness/persistent_agent/factory.py) | create_persistent_agent | F_01 |
| [openjiuwen/harness/persistent_agent/schema/spec.py](../../../../../openjiuwen/harness/persistent_agent/schema/spec.py) | PersistentAgentSpec | F_01 |
| [openjiuwen/harness/persistent_agent/schema/events.py](../../../../../openjiuwen/harness/persistent_agent/schema/events.py) | AgentEvent、EventType、PausedPayload、FinalPayload | F_02, F_04 |
| [openjiuwen/harness/persistent_agent/ports.py](../../../../../openjiuwen/harness/persistent_agent/ports.py) | CommitPort、ExecutionLinkPort、BudgetPort、GroupContentApprovalRequired | F_02, F_04 |
| [openjiuwen/harness/persistent_agent/schema/port_results.py](../../../../../openjiuwen/harness/persistent_agent/schema/port_results.py) | BudgetAdmission、BudgetReport、ExecutionLink | F_02 |
| [openjiuwen/harness/persistent_agent/execution/binding.py](../../../../../openjiuwen/harness/persistent_agent/execution/binding.py) | InvocationState、invocation_scope、invoke_bound、stream_bound | F_03 |
| [openjiuwen/harness/persistent_agent/execution/stream_lifecycle.py](../../../../../openjiuwen/harness/persistent_agent/execution/stream_lifecycle.py) | NativeStreamTaskLifecycle | F_03 |
| [openjiuwen/harness/persistent_agent/schema/execution.py](../../../../../openjiuwen/harness/persistent_agent/schema/execution.py) | ExecutionContext | F_04 |

### 5.5 附件与原决定的适用范围

附件按原 F 的来源保存历史目标、约束、备选和预期场景，可能包含已被后续修订替代的决定。与当前接口不符时先读本专题的代码输入和相应 F 的演进记录；不能因文件在 proposals 中就重新采用旧草案。

## 6. 影响面与实施设计

### 6.1 独立实施与验证单元

| 实施单元 | 实施记录与独立边界 | 现有回归入口 |
| --- | --- | --- |
| F_01 | [F_01 Persistent Agent Spec 与 DeepAgent 装配接入：实施与决策记录](../../../feature-impl/F_20261012_persistent-agent-construction-and-isolation_spec-and-deep-agent-construction.md) | [test_construction.py](../../../../../tests/unit_tests/harness/persistent_agent/test_construction.py) |
| F_02 | [F_02 Persistent Agent 执行事件与宿主端口结果协议：实施与决策记录](../../../feature-impl/F_20260929_persistent-agent-construction-and-isolation_execution-protocol.md) | [test_protocol.py](../../../../../tests/unit_tests/harness/persistent_agent/test_protocol.py)、[test_emitter.py](../../../../../tests/unit_tests/harness/persistent_agent/test_emitter.py) |
| F_03 | [F_03 Persistent Agent 执行绑定与调用隔离：实施与决策记录](../../../feature-impl/F_20260929_persistent-agent-construction-and-isolation_invocation-binding-and-isolation.md) | [test_binding.py](../../../../../tests/unit_tests/harness/persistent_agent/test_binding.py) |
| F_04 | [F_04 Persistent Agent 契约收敛：实施与决策记录](../../../feature-impl/F_20261007_persistent-agent-construction-and-isolation_contract-convergence.md) | [test_protocol.py](../../../../../tests/unit_tests/harness/persistent_agent/test_protocol.py)、[test_construction.py](../../../../../tests/unit_tests/harness/persistent_agent/test_construction.py) |

最低开发前置是取得本专题实际消费的已有 DTO、可信上下文、配置或端口，可用可控时钟、存储和平台替身独立验证本职责。真实模型、应用凭据或平台条件只在相应联合验收中要求；不把所有关联专题互相列为必须等待的开工条件。

协作与契约阅读入口：[Persistent Agent 执行入口与原生确认恢复](../D_20261106_1713_persistent-agent-execution-and-confirmation/design.md)、[JiuwenMate Core 宿主契约适配](../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20261106_1641_jiuwenmate-persistent-agent-host/design.md)（合并前原文，现行设计见该页首节）。跨仓契约在其归属仓维护，不把对端内部机制复制成另一份相同方案。

### 6.2 文档与交付同步

进度、负责人和原验收编号由 [既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md) 维护。本次仅调整 D/F/附件归属和导航；后续实现若改变目标或关键契约须重新确认，实际执行与偏差归 F，契约变化再同步相应 S。

## 7. 兼容与迁移

保留原生公开 API 和普通 DeepAgent 默认行为；Persistent 只在自己的构造与调用路径增加校验。历史已移除的 ControlPort、旧身份字段或事件形状不因原附件存在而恢复。

文件迁移保留 F 的稳定 id、原作者、日期、历史验证和未知关联；附件 source_id、作者与原设计正文保留，路径和所属专题链接随迁移更新。不安装新钩子、不更改部署配置或进行数据迁移。

## 8. 验证设计与通过条件

下表汇总本专题可独立检查的场景，不替代附件和开发计划中的原 PA/JM 编号，也不登记新的通过结果。回归入口见第 6 节；执行版本、命令、失败和真实环境证据只写入对应 F。

| 场景 | 准备与操作 | 通过条件 |
| --- | --- | --- |
| 正常构造与调用 | 用真实本地 Session/DeepAgent 与禁止访问的宿主替身构造并完成单轮调用。 | 身份和指纹匹配，构造不访问模型或端口，调用只使用本 owner 资源。 |
| 错误与重入 | 重复使用上下文、变更配置或身份，并在调用中并发进入同一绑定。 | 模型调用前明确拒绝；不清理另一实例工具、不留下活动占用。 |
| 取消与兼容 | 控制原生生产者和 commit 的退出顺序，交错 abort、close 和流提前关闭。 | 关闭返回前本实例收尾完成，个人版默认流与其他绑定不受影响。 |

并发、超时和故障场景需控制实际执行顺序并独立观察最终状态或副作用；仅看到返回文案、快照或队列接受不足以判定通过。涉及真实平台、模型、生产存储与部署依赖时，组件验证与真实联调分别记录，不能相互替代。

## 9. 设计风险与已知限制

此专题只证明构造和调用隔离，不承诺宿主单 Session 调度、外部副作用去重、task-loop 或子代理闭环。

原 F 中已经发现的缺陷、未实现项和验证缺口继续在原处维护；本稿只明确本目标成立的前提和边界。若前提或外部协议变化，先核对对应接口和真实消费者，不由文档整理自动扩大能力范围。

## 10. 按日期记录的评审与设计修订

本专题从 [D-20261106-1641-persistent-agent-execution-and-context](../D_20261106_1641_persistent-agent-execution-context/design.md) 原归并范围拆出，继承本页列明的 F 与原设计输入；这项文档关系不表示原阶段已经存在本 D，也不替代 F 中的真实审批或验证事实。

2026-11-06：依据用户“合理拆分、补齐正文并保持代码一致”的授权整理文档范围，明确机制、失败责任和验收条件。此项只确认整理动作的授权，不代表已对本稿逐项设计完成评审；保持 draft，reviewers 为空，不填写批准或交付日期。

### 2026-11-07 生命周期校准

依据用户本次授权，核对[既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md)中的 PA-01～PA-04 及 [F_01_spec-and-deep-agent-construction](../../../feature-impl/F_20261012_persistent-agent-construction-and-isolation_spec-and-deep-agent-construction.md)、[F_02_execution-protocol](../../../feature-impl/F_20260929_persistent-agent-construction-and-isolation_execution-protocol.md)、[F_03_invocation-binding-and-isolation](../../../feature-impl/F_20260929_persistent-agent-construction-and-isolation_invocation-binding-and-isolation.md)、[F_04_contract-convergence](../../../feature-impl/F_20261007_persistent-agent-construction-and-isolation_contract-convergence.md)，仅校准已有专题的管理阶段。开发计划已将 PA-01～PA-04 记为已完成；F_01～F_04 的独立验收覆盖构造、协议、绑定隔离与原生单轮流收尾。本专题不承担 M1 宿主集成或扩展执行模式，相关未验收项不扩大为本专题的交付条件。

按上述独立交付边界迁入 archive，status 为 shipped；archived-date 仅记录本次设计资产归档管理日期，不充当原始交付或验收日期。原作者、created、历史确认和验证事实保留；不补 approved-date、验收日期或评审人。本次未重跑业务测试，也未重新执行平台验收；2026-11-06 的 draft 记录保留为当日事实，当前阶段以 frontmatter 为准。

## 11. 参考与开发交接

| 原实施标识 | 历史设计输入 | 实际实施与证据 |
| --- | --- | --- |
| F_01_spec-and-deep-agent-construction | [F_01_spec-and-deep-agent-construction.md](../../../feature-impl/F_20261012_persistent-agent-construction-and-isolation_spec-and-deep-agent-construction.md#2-%E7%89%B9%E6%80%A7%E5%AE%9A%E4%B9%89%E4%B8%8E%E8%AE%BE%E8%AE%A1) | [F_01 Persistent Agent Spec 与 DeepAgent 装配接入：实施与决策记录](../../../feature-impl/F_20261012_persistent-agent-construction-and-isolation_spec-and-deep-agent-construction.md) |
| F_02_execution-protocol | [F_02_execution-protocol.md](../../../feature-impl/F_20260929_persistent-agent-construction-and-isolation_execution-protocol.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4) | [F_02 Persistent Agent 执行事件与宿主端口结果协议：实施与决策记录](../../../feature-impl/F_20260929_persistent-agent-construction-and-isolation_execution-protocol.md) |
| F_03_invocation-binding-and-isolation | [F_03_invocation-binding-and-isolation.md](../../../feature-impl/F_20260929_persistent-agent-construction-and-isolation_invocation-binding-and-isolation.md#2-%E7%89%B9%E6%80%A7%E5%AE%9A%E4%B9%89%E4%B8%8E%E8%AF%A6%E7%BB%86%E8%AE%BE%E8%AE%A1) | [F_03 Persistent Agent 执行绑定与调用隔离：实施与决策记录](../../../feature-impl/F_20260929_persistent-agent-construction-and-isolation_invocation-binding-and-isolation.md) |
| F_04_contract-convergence | [F_04_contract-convergence.md](../../../feature-impl/F_20261007_persistent-agent-construction-and-isolation_contract-convergence.md#2-%E7%89%B9%E6%80%A7%E5%AE%9A%E4%B9%89%E4%B8%8E%E8%AF%A6%E7%BB%86%E8%AE%BE%E8%AE%A1) | [F_04 Persistent Agent 契约收敛：实施与决策记录](../../../feature-impl/F_20261007_persistent-agent-construction-and-isolation_contract-convergence.md) |

开发交接以本目标、现行契约、第 5 节权威边界和第 8 节通过条件为依据；需要决策的目标变化先确认。本文不授权功能实现、提交、推送、平台操作或 PR；实际结果和未覆盖范围继续由关联 F 记录。


## 补整理时的来源核对

### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_01_spec-and-deep-agent-construction.md · 2. 特性定义与设计](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_01_spec-and-deep-agent-construction.md#2-%E7%89%B9%E6%80%A7%E5%AE%9A%E4%B9%89%E4%B8%8E%E8%AE%BE%E8%AE%A1)。
- [F_02_execution-protocol.md · 2. 背景、目标与范围](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_02_execution-protocol.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4)。
- [F_03_invocation-binding-and-isolation.md · 2. 特性定义与详细设计](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_03_invocation-binding-and-isolation.md#2-%E7%89%B9%E6%80%A7%E5%AE%9A%E4%B9%89%E4%B8%8E%E8%AF%A6%E7%BB%86%E8%AE%BE%E8%AE%A1)。
- [F_04_contract-convergence.md · 2. 特性定义与详细设计](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_04_contract-convergence.md#2-%E7%89%B9%E6%80%A7%E5%AE%9A%E4%B9%89%E4%B8%8E%E8%AF%A6%E7%BB%86%E8%AE%BE%E8%AE%A1)。
