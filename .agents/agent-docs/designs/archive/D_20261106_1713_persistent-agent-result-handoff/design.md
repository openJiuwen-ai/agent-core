---
id: D-20261106-1713-persistent-agent-output-and-file-handoff
type: D
slug: persistent-agent-output-and-file-handoff
author: henry hu
created: '2026-11-06'
reviewers: []
title: Persistent Agent 结果与文件交接
status: shipped
stage: archive
updated: '2026-11-06'
scope: 包含答案分段、share_file 登记、文件核验、结束候选与重交；不承担平台发送授权、回执判定或业务内容跨群批准。
domain: harness
modules:
- persistent-agent
legacy_module_refs:
- openjiuwen/harness/persistent_agent
related:
- D-20261106-1713-persistent-agent-execution-and-confirmation
- D-20261106-1713-persistent-agent-workspace-and-tool-effects
- D-20261106-1641-persistent-agent-execution-and-context
plan: ../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md
files: []
archived-date: null
legacy_plan: ../../../implementation-records/persistent-agent-development-plan.md
path_topic: persistent-agent-result-handoff
lifecycle_history:
- date: '2026-11-07'
  action: archive
  basis: 此日记录文档资产的归档管理操作；原始归档日期未载。
source_path_date: '2026-10-14'
source_path_date_note: 原设计输入摘自 F_18_output-handoff，来源记录日期一致。
related_pending:
- jiuwenswarm/D-20261106-1713-jiuwenmate-im-ingress-and-result-delivery
related_note: 这些专题原稿的身份已核实，待配套专题落地后补正式 related；本次仅保留可独立核验的当前关联。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
source_plan: ../../../development-plans/P_20261025_persistent-agent.md#plan-D-20261106-1713-persistent-agent-output-and-file-handoff
---

# Persistent Agent 结果与文件交接

## 1. 设计定位与阅读说明

把模型最终答案和获授权文件完整交给宿主，支持幂等重交而不把候选交出误认为真实渠道送达。

本专题以独立目标、职责和验收边界组织 1 个历史实施单元。正文说明机制和通过条件；附件保存原方案输入，F 保存实际实施、真实确认、验证结果及偏差。本文为历史方案的补整理资产，生命周期按第 10 节的既有实施与交付依据校准；不追认缺失的历史审批或验收。

## 2. 背景、目标与范围

### 2.1 背景与问题

模型最终文本和 share_file 工具结果需要转换为宿主可保存的候选。登记、交接时读取、结束记账和渠道发送发生在不同时间，文件还可能变化，因此须定义候选形成时刻与重交身份。

### 2.2 范围与非目标

包含答案分段、share_file 登记、文件核验、结束候选与重交；不承担平台发送授权、回执判定或业务内容跨群批准。

本次拆分不更改运行代码、持久化结构或公开 API，也不追认真实平台或生产部署已经完成联合验收。原 PA/JM 验收编号和证据继续从相关 F 与附件定位。

## 3. 设计约束、假设与待决问题

- 模块依据：[概览](../../../architecture/harness/persistent-agent/overview.md)、[架构](../../../architecture/harness/persistent-agent/architecture.md)。以已核实代码和当前 S 校准设计，不用旧方案覆盖现行接口。
- 现行契约：[S_02_events-and-result-handoff](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_02_events-and-result-handoff.md)；正文不复制第二套字段定义。
- 第 5 节源码映射和下表是设计输入，不是本次运行测试报告；所有原执行结果仍在 F，未知环境与平台条件不能由替身结果补齐。

| 实施单元 | 当前代码输入 | 适用边界 |
| --- | --- | --- |
| [F_18](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_18_output-handoff.md) | ShareFileTool、候选登记与 handoff 检查，以及执行收尾的候选交接实现均已存在。 | 候选交给宿主不等于平台已送达；宿主确认、文件来源和真实渠道需要独立验证。 |

## 4. 总体方案与设计取舍

### 4.1 机制与责任

share_file 在当前读范围内检查普通文件及大小，登记路径、共享方式和说明，不保存登记时的文件摘要；执行收尾先确认登记结果仍在最终窗口可见，再重新核对读范围、解析路径并读取文件，以本次实际读取的摘要和大小形成候选。长最终答案按事件容量分段，不能静默截断。候选拥有稳定输出标识，结束事件引用它们；EventEmitter 结束记账失败时按原对象重交候选并重试终态，宿主据稳定事件/输出身份去重。

### 4.2 选择、依据与代价

以下整理现有代码和历史方案体现的取舍，不声称本次重新评估或批准了新的候选。原文中真实讨论过的替代方案保留在附件；未记录的候选不补造。

1. 完整分段保留回答原文，代价是宿主必须按顺序组装，不能把每一片都当成独立完成。
2. 登记保存共享意图，候选绑定交接时读到的内容；代价是登记不冻结字节，宿主保存和投递仍须核验候选摘要。
3. 有限幂等重交降低结束记账失败影响，但不假定跨端口事务或无限重试安全。

### 4.3 正常链路与完成条件

1. 工具登记文件前取得读授权并核对逻辑路径、文件事实和登记约束。
2. 模型输出形成最终答案，收尾检查哪些文件登记结果确实进入最终窗口。
3. 按容量完整分段产生候选，终态引用相同候选，不因长度超限丢弃正文。
4. 首次结束记账失败时重交原候选与原终态；宿主完成后续允许发送、投递和回执。

```mermaid
sequenceDiagram
  participant A as Core 执行收尾
  participant H as 宿主提交端口
  participant P as 平台投递
  A->>H: 按稳定身份交出候选
  A->>H: 交出引用候选的终态
  Note over A,H: 首次终态记账失败时有限重交原对象
  H->>P: 单独检查授权并投递
  P-->>H: 实际响应或回执
  Note over H,P: 接收候选不等于已经送达
```

## 5. 详细设计

### 5.1 数据、身份与状态权威

Registration、output_id、target_ref、share_mode、文件摘要与原 event_id 分担登记、业务输出和事件重交身份。候选引用不等于审批，文件路径不等于平台附件或用户已经收到。

### 5.2 错误、失败与副作用

文件不是普通文件、越界、不可读、超限或登记结果未可见时不能交出相应文件；任一准备失败使整批候选不交出。登记后内容变化不一概拒绝：只要当前读取仍合法，就以交接时读到的字节生成新候选；候选形成后文件与摘要不符，由宿主按候选保存和发送检查拒绝。结束记账再次失败应显式停止，不伪造 completed。未知渠道回执与输出存在不能互相推导。

### 5.3 并发、顺序与提交边界

候选内容和标识一旦形成，重交不能改写；不同 Execution 的输出与事件去重层级分开。检查文件到实际读取存在变更窗口，按现有校验失败处理，不能把检查结果描述为永久有效。

### 5.4 代码职责与接口定位

下表只列当前实际存在的职责入口，详细签名和字段以链接代码为准；不把计划文件填成已有实现。

| 源码 | 当前职责入口 | 对应实施单元 |
| --- | --- | --- |
| [openjiuwen/harness/persistent_agent/execution/handoff.py](../../../../../openjiuwen/harness/persistent_agent/execution/handoff.py) | HandoffFileError、Registration、PreparedBatch、is_logical_path | F_18 |
| [openjiuwen/harness/persistent_agent/execution/share_file.py](../../../../../openjiuwen/harness/persistent_agent/execution/share_file.py) | ShareFileTool、ShareFileRail | F_18 |
| [openjiuwen/harness/persistent_agent/execution/entries.py](../../../../../openjiuwen/harness/persistent_agent/execution/entries.py) | redact_arguments、execute_persistent_request、resume_persistent_request、abort_persistent_request | F_18 |

### 5.5 附件与原决定的适用范围

附件按原 F 的来源保存历史目标、约束、备选和预期场景，可能包含已被后续修订替代的决定。与当前接口不符时先读本专题的代码输入和相应 F 的演进记录；不能因文件在 proposals 中就重新采用旧草案。

## 6. 影响面与实施设计

### 6.1 独立实施与验证单元

| 实施单元 | 实施记录与独立边界 | 现有回归入口 |
| --- | --- | --- |
| F_18 | [F_18 Persistent Agent 候选回复与文件结果的可靠交接：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_18_output-handoff.md) | [test_handoff.py](../../../../../tests/unit_tests/harness/persistent_agent/test_handoff.py)、[test_share_file.py](../../../../../tests/unit_tests/harness/persistent_agent/test_share_file.py) |

最低开发前置是取得本专题实际消费的已有 DTO、可信上下文、配置或端口，可用可控时钟、存储和平台替身独立验证本职责。真实模型、应用凭据或平台条件只在相应联合验收中要求；不把所有关联专题互相列为必须等待的开工条件。

协作与契约阅读入口：[Persistent Agent 执行入口与原生确认恢复](../D_20261106_1713_persistent-agent-execution-and-confirmation/design.md)、[Persistent Agent 工作空间访问与工具副作用](../D_20261106_1713_persistent-agent-workspace-and-tool-effects/design.md)、JiuwenMate IM 接入与候选结果投递（原入口待配套交付）。跨仓契约在其归属仓维护，不把对端内部机制复制成另一份相同方案。

### 6.2 文档与交付同步

进度、负责人和原验收编号由 [既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md) 维护。本次仅调整 D/F/附件归属和导航；后续实现若改变目标或关键契约须重新确认，实际执行与偏差归 F，契约变化再同步相应 S。

## 7. 兼容与迁移

沿用现有候选 DTO、答案分段与宿主去重契约，不重新生成业务结果。文件只读授权和来源分享批准仍由对应机制控制，不因 share_file 注册而放宽。

文件迁移保留 F 的稳定 id、原作者、日期、历史验证和未知关联；附件 source_id、作者与原设计正文保留，路径和所属专题链接随迁移更新。不安装新钩子、不更改部署配置或进行数据迁移。

## 8. 验证设计与通过条件

下表汇总本专题可独立检查的场景，不替代附件和开发计划中的原 PA/JM 编号，也不登记新的通过结果。回归入口见第 6 节；执行版本、命令、失败和真实环境证据只写入对应 F。

| 场景 | 准备与操作 | 通过条件 |
| --- | --- | --- |
| 长答案与文件 | 用超过单事件容量的文本及允许范围内文件，观察所有候选和终态引用。 | 分片还原完整原文，文件事实与引用一致，不出现未登记或不可见的文件候选。 |
| 重交与变更 | 分别在登记后、候选形成后修改文件，并注入第一次和第二次结束记账失败。 | 登记后合法变更以交接实读摘要形成候选；候选形成后的摘要不符由宿主拒绝。第一次重交复用原候选/事件身份，再次失败显式停止。 |
| 宿主接收边界 | 接收候选但延迟或拒绝平台投递，检查用户可见状态。 | 交出、允许发送和送达分开，不以 Core completed 代替平台回执。 |

并发、超时和故障场景需控制实际执行顺序并独立观察最终状态或副作用；仅看到返回文案、快照或队列接受不足以判定通过。涉及真实平台、模型、生产存储与部署依赖时，组件验证与真实联调分别记录，不能相互替代。

## 9. 设计风险与已知限制

平台发送与权限核验需要宿主独立实现和验收；单元验证不证明真实附件上传、文件保留或平台送达。

原 F 中已经发现的缺陷、未实现项和验证缺口继续在原处维护；本稿只明确本目标成立的前提和边界。若前提或外部协议变化，先核对对应接口和真实消费者，不由文档整理自动扩大能力范围。

## 10. 按日期记录的评审与设计修订

本专题从 [D-20261106-1641-persistent-agent-execution-and-context](../D_20261106_1641_persistent-agent-execution-context/design.md) 原归并范围拆出，继承本页列明的 F 与原设计输入；这项文档关系不表示原阶段已经存在本 D，也不替代 F 中的真实审批或验证事实。

2026-11-06：依据用户“合理拆分、补齐正文并保持代码一致”的授权整理文档范围，明确机制、失败责任和验收条件。此项只确认整理动作的授权，不代表已对本稿逐项设计完成评审；保持 draft，reviewers 为空，不填写批准或交付日期。

### 2026-11-07 生命周期校准

依据用户本次授权，核对[既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md)中的 PA-08 及 [F_18_output-handoff](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_18_output-handoff.md)，仅校准已有专题的管理阶段。F_18 的候选形成与重交已有组件证据，但开发计划及 F 明确保持进行中；宿主候选可靠保存保证 PA-08-V-15 和约定联调仍待关闭。代码提交与组件通过不能替代这项交付确认。

实际实施已发生，迁入 active，status 为 in-development；等待验收或交付确认不自动等于 on-hold，本次没有新的暂停决定。原作者、created、历史确认和验证事实保留；不补 approved-date、验收日期或评审人。本次未重跑业务测试，也未重新执行平台验收；2026-11-06 的 draft 记录保留为当日事实，当前阶段以 frontmatter 为准。

### 2026-11-07 按代码实现认定交付

用户明确本次交付标准为“只要代码已经实现就算已经交付”。按本 D 当前 scope 核对第 5 节实现和实际装配、调用路径：share_file 登记、收尾时文件核验、答案分段、候选整批准备与结束重交均有实现，已接入执行收尾。

据此将本 D 认定为代码已交付，迁入 archive，status 为 shipped；替代本节此前因验收或整体交付确认不足而保持开发阶段的管理判断，原判断及其历史依据保留。archived-date 是本次资产归档管理日期，不追溯原始开发完成日，不补 approved-date 或验收日期。真实平台、浏览器、联调和历史验证缺口继续在原 F/计划中维护，不据 shipped 推断已经验收通过；本次未运行业务测试或平台验收。

F_18 中暂缓的极端确认事件容量遗留仍保留；本次只按用户指定的代码实现口径归档，不将该遗留标为已修复。

## 11. 参考与开发交接

| 原实施标识 | 历史设计输入 | 实际实施与证据 |
| --- | --- | --- |
| F_18_output-handoff | [F_18_output-handoff.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_18_output-handoff.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4) | [F_18 Persistent Agent 候选回复与文件结果的可靠交接：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_18_output-handoff.md) |

开发交接以本目标、现行契约、第 5 节权威边界和第 8 节通过条件为依据；需要决策的目标变化先确认。本文不授权功能实现、提交、推送、平台操作或 PR；实际结果和未覆盖范围继续由关联 F 记录。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20261106_1713_jiuwenmate-im-ingress-delivery/design.md`


### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_18_output-handoff.md · 2. 背景、目标与范围](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_18_output-handoff.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4)。
