---
id: D-20261106-1713-persistent-agent-group-history-and-sharing
type: D
slug: persistent-agent-group-history-and-sharing
author: henry hu
created: '2026-11-06'
reviewers: []
title: Persistent Agent 群历史检索与分享确认
status: shipped
stage: archive
updated: '2026-11-06'
scope: 包含群背景适配、search_group_messages、来源预检和原生分享确认；不维护宿主审批表、成员目录或平台内容缓存。
domain: harness
modules:
- persistent-agent
legacy_module_refs:
- openjiuwen/harness/persistent_agent
related:
- D-20261106-1713-persistent-agent-execution-and-confirmation
- D-20261106-1713-persistent-agent-group-participation
- D-20261106-1641-persistent-agent-execution-and-context
plan: ../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md
files: []
archived-date: null
legacy_plan: ../../../implementation-records/persistent-agent-development-plan.md
path_topic: persistent-agent-group-search-and-share
lifecycle_history:
- date: '2026-11-07'
  action: archive
  basis: 此日记录文档资产的归档管理操作；原始归档日期未载。
source_path_date: null
source_path_date_note: 原设计输入 F_23_group-chat-history-retrieval、F_25_group-sharing-confirmation 未提供唯一原日期。
related_pending:
- jiuwenswarm/D-20261106-1713-jiuwenmate-group-records-search-and-sharing
related_note: 这些专题原稿的身份已核实，待配套专题落地后补正式 related；本次仅保留可独立核验的当前关联。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
source_plan: ../../../development-plans/P_20261025_persistent-agent.md#plan-D-20261106-1713-persistent-agent-group-history-and-sharing
---

# Persistent Agent 群历史检索与分享确认

## 1. 设计定位与阅读说明

允许 Agent 在宿主授权范围内检索群事实，并在读取或释放受保护来源内容前走专用业务分享确认。

本专题以独立目标、职责和验收边界组织 2 个历史实施单元。正文说明机制和通过条件；附件保存原方案输入，F 保存实际实施、真实确认、验证结果及偏差。本文为历史方案的补整理资产，生命周期按第 10 节的既有实施与交付依据校准；不追认缺失的历史审批或验收。

## 2. 背景、目标与范围

### 2.1 背景与问题

群历史检索会从命中摘要进入受保护正文读取，并可能触发来源分享确认。Core 负责精确工具等待与恢复，宿主负责可释放内容及批准记录，必须避免把普通工具同意当成来源批准。

### 2.2 范围与非目标

包含群背景适配、search_group_messages、来源预检和原生分享确认；不维护宿主审批表、成员目录或平台内容缓存。

本次拆分不更改运行代码、持久化结构或公开 API，也不追认真实平台或生产部署已经完成联合验收。原 PA/JM 验收编号和证据继续从相关 F 与附件定位。

## 3. 设计约束、假设与待决问题

- 模块依据：[概览](../../../architecture/harness/persistent-agent/overview.md)、[架构](../../../architecture/harness/persistent-agent/architecture.md)。以已核实代码和当前 S 校准设计，不用旧方案覆盖现行接口。
- 现行契约：[S_09_group-chat-and-knowledge](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_09_group-chat-and-knowledge.md)；正文不复制第二套字段定义。
- 第 5 节源码映射和下表是设计输入，不是本次运行测试报告；所有原执行结果仍在 F，未知环境与平台条件不能由替身结果补齐。

| 实施单元 | 当前代码输入 | 适用边界 |
| --- | --- | --- |
| [F_23](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_23_group-chat-history-retrieval.md) | 注入 group_chat 端口时装配 PersistentGroupMessageSearchTool 和分享 Rail；群背景读取由 ExecutionGroupMessageReader 负责。 | 搜索、来源授权及内容释放由宿主端口配合；当前群读取与跨群分享批准不能互相替代。 |
| [F_25](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_25_group-sharing-confirmation.md) | GroupContentApprovalRequired 与 PersistentGroupShareRail 区分业务分享确认和普通工具许可，并对读取或原 Bash 调用进行前置处理。 | 本记录覆盖 Core 执行侧；引用的其他宿主实现和历史整包通过数不能证明 JiuwenMate 当前真实渠道已验收。 |

## 4. 总体方案与设计取舍

### 4.1 机制与责任

GroupChatPort 提供可信执行归属下的群背景、搜索与内容接口。注入群端口时 Spec 装配专用搜索工具和 PersistentGroupShareRail；模型不传入自选授权列表。宿主遇到来源批准要求时通过 typed 异常与稳定 owner/kind/approval_ref 转成原生等待。批准只允许重新进行宿主授权读取，拒绝只结清对应调用，不把普通工具权限或 full_access 当作分享批准。

### 4.2 选择、依据与代价

以下整理现有代码和历史方案体现的取舍，不声称本次重新评估或批准了新的候选。原文中真实讨论过的替代方案保留在附件；未记录的候选不补造。

1. Core 只管原生等待和工具执行，宿主管数据授权，避免通用框架复制业务审批数据库。
2. 检索命中摘要与正文释放分开，增加往返但避免先泄露内容再征求同意。
3. 业务分享与普通工具许可分开，不能为了可用性复用提问者的全部工具权限。

### 4.3 正常链路与完成条件

1. 宿主按当前成员与平台范围搜索，Core 保留命中完整性和来源标识。
2. 在实际读取、登记或 Bash 来源调用前执行宿主 prepare_tool_call 等预检。
3. 遇到专用分享确认时保存原生等待现场，按精确调用和类型接收答复。
4. 恢复后重新经过宿主授权；拒绝或过期不得释放正文，已完成结果与其他并行调用保持。

## 5. 详细设计

### 5.1 数据、身份与状态权威

GroupMessageQuery、平台范围、来源标识和分页完整性由端口契约定义；approval_ref 是宿主批准记录引用，不是新的访问权。等待 owner/kind 用于恢复精确中断，不允许任意用户输入伪造。

### 5.2 错误、失败与副作用

未知授权、不可核验来源、过期批准或宿主预检失败应阻止内容释放。普通拒绝不删除整窗，也不把其他成功工具结果回退。历史窗口中已披露的派生内容不能靠拒绝新调用自动抹除。

### 5.3 并发、顺序与提交边界

批准与消费之间由宿主核对当前有效记录；Core 不缓存永久授权。并行调用的等待和拒绝按调用身份隔离，不能用一个批准放行整个工具批次；窗口切换导致授权失效由宿主维护，Core 遵守新的预检结果。

### 5.4 代码职责与接口定位

下表只列当前实际存在的职责入口，详细签名和字段以链接代码为准；不把计划文件填成已有实现。

| 源码 | 当前职责入口 | 对应实施单元 |
| --- | --- | --- |
| [openjiuwen/harness/persistent_agent/tools/group_history.py](../../../../../openjiuwen/harness/persistent_agent/tools/group_history.py) | PersistentGroupMessageSearchTool | F_23, F_25 |
| [openjiuwen/harness/persistent_agent/execution/group_history.py](../../../../../openjiuwen/harness/persistent_agent/execution/group_history.py) | ExecutionGroupMessageReader | F_23 |
| [openjiuwen/harness/persistent_agent/schema/spec.py](../../../../../openjiuwen/harness/persistent_agent/schema/spec.py) | PersistentAgentSpec | F_23 |
| [openjiuwen/harness/persistent_agent/execution/group_share_rail.py](../../../../../openjiuwen/harness/persistent_agent/execution/group_share_rail.py) | PersistentGroupShareRail | F_25 |
| [openjiuwen/harness/persistent_agent/ports.py](../../../../../openjiuwen/harness/persistent_agent/ports.py) | CommitPort、ExecutionLinkPort、BudgetPort、GroupContentApprovalRequired | F_25 |

### 5.5 附件与原决定的适用范围

附件按原 F 的来源保存历史目标、约束、备选和预期场景，可能包含已被后续修订替代的决定。与当前接口不符时先读本专题的代码输入和相应 F 的演进记录；不能因文件在 proposals 中就重新采用旧草案。

## 6. 影响面与实施设计

### 6.1 独立实施与验证单元

| 实施单元 | 实施记录与独立边界 | 现有回归入口 |
| --- | --- | --- |
| F_23 | [F_23 Persistent Agent 群聊历史读取与跨群检索：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_23_group-chat-history-retrieval.md) | [test_group_history.py](../../../../../tests/unit_tests/harness/persistent_agent/test_group_history.py)、[test_platform_search.py](../../../../../tests/unit_tests/harness/persistent_agent/test_platform_search.py) |
| F_25 | [F_25 Persistent Agent 跨群分享原生确认与等待现场结清：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_25_group-sharing-confirmation.md) | [test_group_sharing.py](../../../../../tests/unit_tests/harness/persistent_agent/test_group_sharing.py) |

最低开发前置是取得本专题实际消费的已有 DTO、可信上下文、配置或端口，可用可控时钟、存储和平台替身独立验证本职责。真实模型、应用凭据或平台条件只在相应联合验收中要求；不把所有关联专题互相列为必须等待的开工条件。

协作与契约阅读入口：[Persistent Agent 执行入口与原生确认恢复](../D_20261106_1713_persistent-agent-execution-and-confirmation/design.md)、[Persistent Agent 群消息参与判断](../D_20261106_1713_persistent-agent-group-participation/design.md)、JiuwenMate 群协作、历史检索与来源分享（原入口待配套交付）。跨仓契约在其归属仓维护，不把对端内部机制复制成另一份相同方案。

### 6.2 文档与交付同步

进度、负责人和原验收编号由 [既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md) 维护。本次仅调整 D/F/附件归属和导航；后续实现若改变目标或关键契约须重新确认，实际执行与偏差归 F，契约变化再同步相应 S。

## 7. 兼容与迁移

保留已有群端口可选钩子和 typed 分享异常；未实现钩子的宿主维持原行为，不能宣称已经具备同样的来源保护。与 JiuwenMate 的具体审批表及 RPC 只通过契约关联。

文件迁移保留 F 的稳定 id、原作者、日期、历史验证和未知关联；附件 source_id、作者与原设计正文保留，路径和所属专题链接随迁移更新。不安装新钩子、不更改部署配置或进行数据迁移。

## 8. 验证设计与通过条件

下表汇总本专题可独立检查的场景，不替代附件和开发计划中的原 PA/JM 编号，也不登记新的通过结果。回归入口见第 6 节；执行版本、命令、失败和真实环境证据只写入对应 F。

| 场景 | 准备与操作 | 通过条件 |
| --- | --- | --- |
| 合法检索与批准读取 | 对允许的群和平台运行专用检索，再经过宿主预检与一次批准读取。 | 来源、完整性和批准范围可追溯；未批准之前没有正文提前释放。 |
| 拒绝与并行 | 同批次含普通读、分享读和 Bash 来源调用，分别拒绝、过期或改变窗口。 | 只结清匹配调用；其他真实结果保留，普通 full_access 不绕过来源批准。 |
| 伪造与失效 | 传入错误 owner、approval_ref、平台或来源标识，并撤销宿主授权。 | 错误或失效记录无法恢复受保护读取，不混淆跨群业务批准与工具许可。 |

并发、超时和故障场景需控制实际执行顺序并独立观察最终状态或副作用；仅看到返回文案、快照或队列接受不足以判定通过。涉及真实平台、模型、生产存储与部署依赖时，组件验证与真实联调分别记录，不能相互替代。

## 9. 设计风险与已知限制

本专题不保证宿主 owner RPC、成员服务、消费崩溃间隙或真实 IM 平台已经验收；这些由对端 F 和部署证据说明。

原 F 中已经发现的缺陷、未实现项和验证缺口继续在原处维护；本稿只明确本目标成立的前提和边界。若前提或外部协议变化，先核对对应接口和真实消费者，不由文档整理自动扩大能力范围。

## 10. 按日期记录的评审与设计修订

本专题从 [D-20261106-1641-persistent-agent-execution-and-context](../D_20261106_1641_persistent-agent-execution-context/design.md) 原归并范围拆出，继承本页列明的 F 与原设计输入；这项文档关系不表示原阶段已经存在本 D，也不替代 F 中的真实审批或验证事实。

2026-11-06：依据用户“合理拆分、补齐正文并保持代码一致”的授权整理文档范围，明确机制、失败责任和验收条件。此项只确认整理动作的授权，不代表已对本稿逐项设计完成评审；保持 draft，reviewers 为空，不填写批准或交付日期。

### 2026-11-07 生命周期校准

依据用户本次授权，核对[既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md)中的 PA-23 及 F_25 及 [F_23_group-chat-history-retrieval](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_23_group-chat-history-retrieval.md)、[F_25_group-sharing-confirmation](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_25_group-sharing-confirmation.md)，仅校准已有专题的管理阶段。专用检索与分享等待已有实现和本地证据；F_23 仍记录批量关键词扩展未验证及跨仓闭环待验证，F_25 的执行侧证据不等于 JiuwenMate 的真实来源授权与渠道验收，整体交付尚未确认。

实际实施已发生，迁入 active，status 为 in-development；等待验收或交付确认不自动等于 on-hold，本次没有新的暂停决定。原作者、created、历史确认和验证事实保留；不补 approved-date、验收日期或评审人。本次未重跑业务测试，也未重新执行平台验收；2026-11-06 的 draft 记录保留为当日事实，当前阶段以 frontmatter 为准。

### 2026-11-07 按代码实现认定交付

用户明确本次交付标准为“只要代码已经实现就算已经交付”。按本 D 当前 scope 核对第 5 节实现和实际装配、调用路径：群背景读取、专用历史搜索及分享 Rail 已在 Spec 装配；来源批准、原生等待与恢复处理有实现。

据此将本 D 认定为代码已交付，迁入 archive，status 为 shipped；替代本节此前因验收或整体交付确认不足而保持开发阶段的管理判断，原判断及其历史依据保留。archived-date 是本次资产归档管理日期，不追溯原始开发完成日，不补 approved-date 或验收日期。真实平台、浏览器、联调和历史验证缺口继续在原 F/计划中维护，不据 shipped 推断已经验收通过；本次未运行业务测试或平台验收。

## 11. 参考与开发交接

| 原实施标识 | 历史设计输入 | 实际实施与证据 |
| --- | --- | --- |
| F_23_group-chat-history-retrieval | [F_23_group-chat-history-retrieval.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_23_group-chat-history-retrieval.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4) | [F_23 Persistent Agent 群聊历史读取与跨群检索：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_23_group-chat-history-retrieval.md) |
| F_25_group-sharing-confirmation | [F_25_group-sharing-confirmation.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_25_group-sharing-confirmation.md#%E8%83%8C%E6%99%AF%E8%8C%83%E5%9B%B4%E4%B8%8E%E7%BA%A6%E6%9D%9F) | [F_25 Persistent Agent 跨群分享原生确认与等待现场结清：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_25_group-sharing-confirmation.md) |

开发交接以本目标、现行契约、第 5 节权威边界和第 8 节通过条件为依据；需要决策的目标变化先确认。本文不授权功能实现、提交、推送、平台操作或 PR；实际结果和未覆盖范围继续由关联 F 记录。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20261106_1713_jiuwenmate-group-collaboration/design.md`


### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_23_group-chat-history-retrieval.md · 2. 背景、目标与范围](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_23_group-chat-history-retrieval.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4)。
- [F_25_group-sharing-confirmation.md · 背景、范围与约束](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_25_group-sharing-confirmation.md#%E8%83%8C%E6%99%AF%E8%8C%83%E5%9B%B4%E4%B8%8E%E7%BA%A6%E6%9D%9F)。
