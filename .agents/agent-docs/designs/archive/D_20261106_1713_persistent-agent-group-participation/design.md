---
id: D-20261106-1713-persistent-agent-group-participation
type: D
slug: persistent-agent-group-participation
author: henry hu
created: '2026-11-06'
reviewers: []
title: Persistent Agent 群消息参与判断
status: shipped
stage: archive
updated: '2026-11-06'
scope: 包含群消息轻量判断、显式提及的降级、参与事件与忽略结束；不定义群应用绑定、投递或群记录授权。
domain: harness
modules:
- persistent-agent
legacy_module_refs:
- openjiuwen/harness/persistent_agent
related:
- D-20261106-1713-persistent-agent-execution-and-confirmation
- D-20261106-1641-persistent-agent-execution-and-context
plan: ../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md
files: []
archived-date: null
legacy_plan: ../../../implementation-records/persistent-agent-development-plan.md
lifecycle_history:
- date: '2026-11-07'
  action: archive
  basis: 此日记录文档资产的归档管理操作；原始归档日期未载。
path_topic: persistent-agent-group-participation
source_path_date: '2026-10-09'
source_path_date_note: 原设计输入摘自 F_07_group-participation，来源记录日期一致。
related_pending:
- jiuwenswarm/D-20261106-1713-jiuwenmate-group-records-search-and-sharing
- jiuwenswarm/D-20261106-1713-jiuwenmate-im-ingress-and-result-delivery
related_note: 这些专题原稿的身份已核实，待配套专题落地后补正式 related；本次仅保留可独立核验的当前关联。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
source_plan: ../../../development-plans/P_20261025_persistent-agent.md#plan-D-20261106-1713-persistent-agent-group-participation
---

# Persistent Agent 群消息参与判断

## 1. 设计定位与阅读说明

在读取本 Agent 私有窗口和执行普通任务前，判断群消息是否应由该 Agent 响应，保持职责、来源和预算边界。

本专题以独立目标、职责和验收边界组织 1 个历史实施单元。正文说明机制和通过条件；附件保存原方案输入，F 保存实际实施、真实确认、验证结果及偏差。本文为历史方案的补整理资产，生命周期按第 10 节的既有实施与交付依据校准；不追认缺失的历史审批或验收。

## 2. 背景、目标与范围

### 2.1 背景与问题

群内普通消息并不都需要员工响应。参与判断必须在加载私有执行窗口前决定是否进入任务，且不能因模型或预算判断失败就对所有群消息开放响应。

### 2.2 范围与非目标

包含群消息轻量判断、显式提及的降级、参与事件与忽略结束；不定义群应用绑定、投递或群记录授权。

本次拆分不更改运行代码、持久化结构或公开 API，也不追认真实平台或生产部署已经完成联合验收。原 PA/JM 验收编号和证据继续从相关 F 与附件定位。

## 3. 设计约束、假设与待决问题

- 模块依据：[概览](../../../architecture/harness/persistent-agent/overview.md)、[架构](../../../architecture/harness/persistent-agent/architecture.md)。以已核实代码和当前 S 校准设计，不用旧方案覆盖现行接口。
- 现行契约：[S_01_public-api-and-execution](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_01_public-api-and-execution.md)、[S_09_group-chat-and-knowledge](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_09_group-chat-and-knowledge.md)；正文不复制第二套字段定义。
- 第 5 节源码映射和下表是设计输入，不是本次运行测试报告；所有原执行结果仍在 F，未知环境与平台条件不能由替身结果补齐。

| 实施单元 | 当前代码输入 | 适用边界 |
| --- | --- | --- |
| [F_07](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_07_group-participation.md) | judge_participation 在群消息正式执行前判定参与；执行入口保留独立的群消息分支。 | 组件判断、真实群成员身份和平台消息投递是不同验证层级，不能合并为已验收。 |

## 4. 总体方案与设计取舍

### 4.1 机制与责任

正式入口仅对新的 group_message 调用 judge_participation。判断使用可信当前消息、近期群背景与宿主提供的本次职责补充，以独立模型调用产生参与决定并走预算准入及用量报告。忽略消息形成明确结局，不进入普通私有窗口执行；显式提及与普通消息采用不同的错误降级，不能因判断失败任意扩大响应。

### 4.2 选择、依据与代价

以下整理现有代码和历史方案体现的取舍，不声称本次重新评估或批准了新的候选。原文中真实讨论过的替代方案保留在附件；未记录的候选不补造。

1. 先做职责判断减少无关响应，但会增加独立模型调用与预算消耗。
2. 判断输入只包括有界群事实和职责，不以完整私有历史改善判断，从而保持群触发与私有执行边界。
3. 显式提及与普通群消息的降级不同，是既有可用性取舍，不能把错误一律当成允许响应。

### 4.3 正常链路与完成条件

1. 宿主冻结群消息来源和当前职责，Core 核对请求及群端口。
2. 读取必要的近期群背景，进行预算受控的轻量参与判断，不暴露私有工作窗口。
3. 校验模型判断字段并产生 participation.decided；显式提及按既有规则处理降级。
4. ignore 路径结束；需要响应或插话时才进入后续状态加载和任务执行。

## 5. 详细设计

### 5.1 数据、身份与状态权威

参与决定、依据消息引用、model_call_id 和需要等待的标记属于本 Execution 的事件。宿主群成员身份和资料授权仍由可信端口提供；模型输出不能新增成员身份。

### 5.2 错误、失败与副作用

预算拒绝、模型失败、不可解析判断和缺少可信群背景按原分支失败或降级，保留未知用量。忽略后不得继续发普通任务候选，不能因普通判断重试给其他 Session 造成控制影响。

### 5.3 并发、顺序与提交边界

参与判断在正式私有状态加载前执行；宿主负责同一消息的接收去重与 Session 排队。对判断结果的等待不等于持有平台执行权，超时不能创建第二个同 Session 执行者。

### 5.4 代码职责与接口定位

下表只列当前实际存在的职责入口，详细签名和字段以链接代码为准；不把计划文件填成已有实现。

| 源码 | 当前职责入口 | 对应实施单元 |
| --- | --- | --- |
| [openjiuwen/harness/persistent_agent/execution/participation.py](../../../../../openjiuwen/harness/persistent_agent/execution/participation.py) | ParticipationOutcome、judge_participation | F_07 |
| [openjiuwen/harness/persistent_agent/execution/entries.py](../../../../../openjiuwen/harness/persistent_agent/execution/entries.py) | redact_arguments、execute_persistent_request、resume_persistent_request、abort_persistent_request | F_07 |

### 5.5 附件与原决定的适用范围

附件按原 F 的来源保存历史目标、约束、备选和预期场景，可能包含已被后续修订替代的决定。与当前接口不符时先读本专题的代码输入和相应 F 的演进记录；不能因文件在 proposals 中就重新采用旧草案。

## 6. 影响面与实施设计

### 6.1 独立实施与验证单元

| 实施单元 | 实施记录与独立边界 | 现有回归入口 |
| --- | --- | --- |
| F_07 | [F_07 Persistent Agent 群消息参与判断：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_07_group-participation.md) | [test_group_history.py](../../../../../tests/unit_tests/harness/persistent_agent/test_group_history.py)、[test_entries.py](../../../../../tests/unit_tests/harness/persistent_agent/test_entries.py) |

最低开发前置是取得本专题实际消费的已有 DTO、可信上下文、配置或端口，可用可控时钟、存储和平台替身独立验证本职责。真实模型、应用凭据或平台条件只在相应联合验收中要求；不把所有关联专题互相列为必须等待的开工条件。

协作与契约阅读入口：[Persistent Agent 执行入口与原生确认恢复](../D_20261106_1713_persistent-agent-execution-and-confirmation/design.md)、JiuwenMate 群协作、历史检索与来源分享（原入口待配套交付）、JiuwenMate IM 接入与候选结果投递（原入口待配套交付）。跨仓契约在其归属仓维护，不把对端内部机制复制成另一份相同方案。

### 6.2 文档与交付同步

进度、负责人和原验收编号由 [既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md) 维护。本次仅调整 D/F/附件归属和导航；后续实现若改变目标或关键契约须重新确认，实际执行与偏差归 F，契约变化再同步相应 S。

## 7. 兼容与迁移

沿用参与 DTO 与正式入口分支，个人版默认单 Agent 路径保持。宿主回复策略只是输入及调度边界，不代替 Core 的判断或授权检查。

文件迁移保留 F 的稳定 id、原作者、日期、历史验证和未知关联；附件 source_id、作者与原设计正文保留，路径和所属专题链接随迁移更新。不安装新钩子、不更改部署配置或进行数据迁移。

## 8. 验证设计与通过条件

下表汇总本专题可独立检查的场景，不替代附件和开发计划中的原 PA/JM 编号，也不登记新的通过结果。回归入口见第 6 节；执行版本、命令、失败和真实环境证据只写入对应 F。

| 场景 | 准备与操作 | 通过条件 |
| --- | --- | --- |
| 回应与忽略 | 用有明确职责的 Agent、提及消息和普通群消息运行入口并观察模型输入。 | 判断只见有界群事实；忽略不加载私有窗口，响应才进入后续执行。 |
| 判断失败 | 分别注入预算拒绝、模型异常和格式错误，控制是否显式提及。 | 按原分支产生可解释的结束或降级，不把失败默认为任意群消息都可回复。 |
| 主体与事件 | 交错不同 Agent/Session 的群消息，核对事件引用和用量。 | 决定与预算属于本次执行，群来源不被模型文字替换。 |

并发、超时和故障场景需控制实际执行顺序并独立观察最终状态或副作用；仅看到返回文案、快照或队列接受不足以判定通过。涉及真实平台、模型、生产存储与部署依赖时，组件验证与真实联调分别记录，不能相互替代。

## 9. 设计风险与已知限制

该专题不能证明真实 IM 提及识别、群名册更新或消息投递效果，宿主必须提供可信来源和渠道验证。

原 F 中已经发现的缺陷、未实现项和验证缺口继续在原处维护；本稿只明确本目标成立的前提和边界。若前提或外部协议变化，先核对对应接口和真实消费者，不由文档整理自动扩大能力范围。

## 10. 按日期记录的评审与设计修订

本专题从 [D-20261106-1641-persistent-agent-execution-and-context](../D_20261106_1641_persistent-agent-execution-context/design.md) 原归并范围拆出，继承本页列明的 F 与原设计输入；这项文档关系不表示原阶段已经存在本 D，也不替代 F 中的真实审批或验证事实。

2026-11-06：依据用户“合理拆分、补齐正文并保持代码一致”的授权整理文档范围，明确机制、失败责任和验收条件。此项只确认整理动作的授权，不代表已对本稿逐项设计完成评审；保持 draft，reviewers 为空，不填写批准或交付日期。

### 2026-11-07 生命周期校准

依据用户本次授权，核对[既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md)中的 PA-07 及 [F_07_group-participation](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_07_group-participation.md)，仅校准已有专题的管理阶段。开发计划将 PA-07 记为已完成，F_07 保留参与判断组件的验收和后续展示修订证据。本专题以参与判断、忽略及事件交接为独立交付范围；真实 IM 接入、成员服务和后续业务投递属于宿主专题，不作为该组件已完成结论的反证。

按上述独立交付边界迁入 archive，status 为 shipped；archived-date 仅记录本次设计资产归档管理日期，不充当原始交付或验收日期。原作者、created、历史确认和验证事实保留；不补 approved-date、验收日期或评审人。本次未重跑业务测试，也未重新执行平台验收；2026-11-06 的 draft 记录保留为当日事实，当前阶段以 frontmatter 为准。

## 11. 参考与开发交接

| 原实施标识 | 历史设计输入 | 实际实施与证据 |
| --- | --- | --- |
| F_07_group-participation | [F_07_group-participation.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_07_group-participation.md#2-%E7%89%B9%E6%80%A7%E5%AE%9A%E4%B9%89%E4%B8%8E%E8%AE%BE%E8%AE%A1) | [F_07 Persistent Agent 群消息参与判断：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_07_group-participation.md) |

开发交接以本目标、现行契约、第 5 节权威边界和第 8 节通过条件为依据；需要决策的目标变化先确认。本文不授权功能实现、提交、推送、平台操作或 PR；实际结果和未覆盖范围继续由关联 F 记录。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20261106_1713_jiuwenmate-group-collaboration/design.md`
- `../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20261106_1713_jiuwenmate-im-ingress-delivery/design.md`


### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_07_group-participation.md · 2. 特性定义与设计](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_07_group-participation.md#2-%E7%89%B9%E6%80%A7%E5%AE%9A%E4%B9%89%E4%B8%8E%E8%AE%BE%E8%AE%A1)。
