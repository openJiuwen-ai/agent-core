---
id: D-20261106-1713-persistent-agent-workspace-and-tool-effects
type: D
slug: persistent-agent-workspace-and-tool-effects
author: henry hu
created: '2026-11-06'
reviewers: []
title: Persistent Agent 工作空间访问与工具副作用
status: shipped
stage: archive
updated: '2026-11-06'
scope: 包含读写 Scope、路径解析、文件工具装配、写前意图与真实结果保留；不提供 OS 沙箱、任意 Bash 隔离或外部副作用的持久恰好一次。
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
path_topic: persistent-agent-workspace-and-tool-effects
source_path_date: null
source_path_date_note: 原设计输入 F_14_workspace-file-read、F_15_tool-intent-before-side-effect、F_16_workspace-file-write 未提供唯一原日期。
related_pending:
- jiuwenswarm/D-20261106-1713-jiuwenmate-workspace-resources-and-knowledge
- jiuwenswarm/D-20261106-1713-jiuwenmate-employee-permissions-and-approvals
related_note: 这些专题原稿的身份已核实，待配套专题落地后补正式 related；本次仅保留可独立核验的当前关联。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
source_plan: ../../../development-plans/P_20261025_persistent-agent.md#plan-D-20261106-1713-persistent-agent-workspace-and-tool-effects
---

# Persistent Agent 工作空间访问与工具副作用

## 1. 设计定位与阅读说明

把可信宿主授予的文件范围落实到实际工具调用，并在有副作用的调用派发前形成可追溯的写意图。

本专题以独立目标、职责和验收边界组织 3 个历史实施单元。正文说明机制和通过条件；附件保存原方案输入，F 保存实际实施、真实确认、验证结果及偏差。本文为历史方案的补整理资产，生命周期按第 10 节的既有实施与交付依据校准；不追认缺失的历史审批或验收。

## 2. 背景、目标与范围

### 2.1 背景与问题

一次文件操作同时经过宿主授权、路径检查、工具派发和实际副作用。路径合法并不代表写操作已记账，写意图也不代表工具已完成；此专题把这些顺序与失败边界放在同一条操作链路核对。

### 2.2 范围与非目标

包含读写 Scope、路径解析、文件工具装配、写前意图与真实结果保留；不提供 OS 沙箱、任意 Bash 隔离或外部副作用的持久恰好一次。

本次拆分不更改运行代码、持久化结构或公开 API，也不追认真实平台或生产部署已经完成联合验收。原 PA/JM 验收编号和证据继续从相关 F 与附件定位。

## 3. 设计约束、假设与待决问题

- 模块依据：[概览](../../../architecture/harness/persistent-agent/overview.md)、[架构](../../../architecture/harness/persistent-agent/architecture.md)。以已核实代码和当前 S 校准设计，不用旧方案覆盖现行接口。
- 现行契约：[S_04_tools-and-workspace](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_04_tools-and-workspace.md)、[S_08_tool-effects-and-intent](../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_08_tool-effects-and-intent.md)；正文不复制第二套字段定义。
- 第 5 节源码映射和下表是设计输入，不是本次运行测试报告；所有原执行结果仍在 F，未知环境与平台条件不能由替身结果补齐。

| 实施单元 | 当前代码输入 | 适用边界 |
| --- | --- | --- |
| [F_14](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_14_workspace-file-read.md) | 读取工具通过 WorkspaceReadScope 和 resolve_read_path 校验授权根、路径及 Session 私有边界。 | host_wide 为可信宿主提供的独立分支；不能把应用提示词或路径校验描述成 OS 沙箱。 |
| [F_15](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_15_tool-intent-before-side-effect.md) | PersistentToolIntentRail 在派发有副作用的工具前等待 TOOL_INTENT 记账；只读分类统一调用 is_read_only_tool_name。 | 稳定 operation_id 和回调内重试状态不等于外部副作用具备跨进程持久去重。 |
| [F_16](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_16_workspace-file-write.md) | WorkspaceWriteScope、resolve_write_path 和 PersistentWorkspaceWriteRail 已存在，Spec 的 workspace_write 分支负责装配。 | 读写能力开关、宿主授权与写前意图仍分别生效；存在写工具不表示任意 Bash 命令受到系统级隔离。 |

## 4. 总体方案与设计取舍

### 4.1 机制与责任

WorkspaceReadScope/WorkspaceWriteScope 由宿主按 Execution 提供。路径策略核对允许根、当前 Session 私有目录、越界与符号链接；可信 host_wide 单独处理。读写 Rail 和工具适配器在实际文件调用上执行这些约束。PersistentToolIntentRail 依据集中只读分类跳过纯读，对其他调用以稳定 operation_id 写入 TOOL_INTENT，等待后复查停止/致命错误，才允许原生派发。

### 4.2 选择、依据与代价

以下整理现有代码和历史方案体现的取舍，不声称本次重新评估或批准了新的候选。原文中真实讨论过的替代方案保留在附件；未记录的候选不补造。

1. 由宿主提供授权、Core 执行路径限制，避免把应用身份逻辑复制进通用工具。
2. 稳定操作标识支持同一调用重试关联，但不承诺跨进程或外部服务的持久去重。
3. 只读名单集中维护而不按工具名称猜测安全性；Bash 的实际效果不能只凭提示词判定。

### 4.3 正常链路与完成条件

1. Spec 仅按 enabled_features 装配工作空间能力，写能力必须具备相应读能力和授权依赖。
2. 每次工具调用取得并验证作用域，规范化路径后检查词法和真实路径边界。
3. 有副作用的调用先提交脱敏参数摘要、指纹和目标引用；意图失败时阻止派发。
4. 工具真实完成事实在结果改写前捕获；停止或缺少结果时保留未知，不把占位说明当成成功回执。

## 5. 详细设计

### 5.1 数据、身份与状态权威

作用域包含工作空间根、允许根、当前 Session 与私有 Session 根；host_wide 是可信宿主选择。写意图包含 tool_call_id、operation_id、参数摘要与指纹，不能携带原始凭据。工具完成回执与文件存在不是同一事实。

### 5.2 错误、失败与副作用

未知或拒绝的 Scope、路径越界、访问其他 Session、无效调用标识都明确失败。写意图记账异常被设为 fatal 并通过原生停止信号阻止工具；不能依赖框架吞掉的回调异常阻止副作用。取消与失败保留已取得的真实结果和未核实效果。

### 5.3 并发、顺序与提交边界

授权检查和文件打开之间不能宣称天然原子；真实路径与版本核对按现有策略执行。await 写意图后需再次遵守停止截止，同一调用重试不能更换参数后复用旧操作身份；不同 owner 不能共享有状态工具实例。

### 5.4 代码职责与接口定位

下表只列当前实际存在的职责入口，详细签名和字段以链接代码为准；不把计划文件填成已有实现。

| 源码 | 当前职责入口 | 对应实施单元 |
| --- | --- | --- |
| [openjiuwen/harness/persistent_agent/workspace/path_policy.py](../../../../../openjiuwen/harness/persistent_agent/workspace/path_policy.py) | WorkspacePathError、ResolvedWorkspacePath、resolve_read_path、observe_version | F_14, F_16 |
| [openjiuwen/harness/persistent_agent/workspace/access.py](../../../../../openjiuwen/harness/persistent_agent/workspace/access.py) | WorkspaceReadScope、WorkspaceAccessPort、validate_read_scope、WorkspaceWriteScope | F_14, F_16 |
| [openjiuwen/harness/persistent_agent/tools/workspace_read.py](../../../../../openjiuwen/harness/persistent_agent/tools/workspace_read.py) | PersistentWorkspaceReadTool、PersistentWorkspaceListTool | F_14 |
| [openjiuwen/harness/persistent_agent/execution/tool_intent_rail.py](../../../../../openjiuwen/harness/persistent_agent/execution/tool_intent_rail.py) | PersistentToolIntentRail | F_15 |
| [openjiuwen/harness/persistent_agent/tools/effect_policy.py](../../../../../openjiuwen/harness/persistent_agent/tools/effect_policy.py) | is_read_only_tool_name | F_15 |
| [openjiuwen/harness/persistent_agent/workspace/file_access.py](../../../../../openjiuwen/harness/persistent_agent/workspace/file_access.py) | WorkspaceWritePreflight、WorkspaceWriteAdapter、PersistentWorkspaceReadRail、PersistentWorkspaceWriteRail | F_16 |

### 5.5 附件与原决定的适用范围

- F_14 / F_16 附件中的工作空间相对路径和 Session 隔离要求适用于普通受限 Scope；可信 host_wide 是现有独立分支，不能一概把绝对路径当成失败。
- 第 8 节越界场景须分别准备受限 Scope 与 host_wide；后者仍受服务进程 OS 权限约束。
- F_15 的 operation_id 与意图屏障只定义派发前记账及调用关联，不提供外部系统的跨进程 exactly-once。

附件按原 F 的来源保存历史目标、约束、备选和预期场景，可能包含已被后续修订替代的决定。与当前接口不符时先读本专题的代码输入和相应 F 的演进记录；不能因文件在 proposals 中就重新采用旧草案。

## 6. 影响面与实施设计

### 6.1 独立实施与验证单元

| 实施单元 | 实施记录与独立边界 | 现有回归入口 |
| --- | --- | --- |
| F_14 | [F_14 Persistent Agent 按调用授权读取办公空间文件：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_14_workspace-file-read.md) | [test_workspace_access.py](../../../../../tests/unit_tests/harness/persistent_agent/test_workspace_access.py)、[test_workspace_path_policy.py](../../../../../tests/unit_tests/harness/persistent_agent/test_workspace_path_policy.py) |
| F_15 | [F_15 Persistent Agent 写操作执行前同步记账意图：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_15_tool-intent-before-side-effect.md) | [test_tool_intent_rail.py](../../../../../tests/unit_tests/harness/persistent_agent/test_tool_intent_rail.py)、[test_effect_policy.py](../../../../../tests/unit_tests/harness/persistent_agent/test_effect_policy.py) |
| F_16 | [F_16 Persistent Agent 按调用授权修改办公空间文件：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_16_workspace-file-write.md) | [test_workspace_write_integration.py](../../../../../tests/unit_tests/harness/persistent_agent/test_workspace_write_integration.py)、[test_workspace_write_path_policy.py](../../../../../tests/unit_tests/harness/persistent_agent/test_workspace_write_path_policy.py) |

最低开发前置是取得本专题实际消费的已有 DTO、可信上下文、配置或端口，可用可控时钟、存储和平台替身独立验证本职责。真实模型、应用凭据或平台条件只在相应联合验收中要求；不把所有关联专题互相列为必须等待的开工条件。

协作与契约阅读入口：[Persistent Agent 执行入口与原生确认恢复](../D_20261106_1713_persistent-agent-execution-and-confirmation/design.md)、JiuwenMate 工作空间、资源与知识装配（原入口待配套交付）、JiuwenMate 员工权限模式与工具审批（原入口待配套交付）。跨仓契约在其归属仓维护，不把对端内部机制复制成另一份相同方案。

### 6.2 文档与交付同步

进度、负责人和原验收编号由 [既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md) 维护。本次仅调整 D/F/附件归属和导航；后续实现若改变目标或关键契约须重新确认，实际执行与偏差归 F，契约变化再同步相应 S。

## 7. 兼容与迁移

保留 Workspace 读写协议、工具默认行为和集中只读分类。full_access 不提升服务进程 OS 权限，也不覆盖群来源分享批准。任何扩张路径或授权范围须另行确认。

文件迁移保留 F 的稳定 id、原作者、日期、历史验证和未知关联；附件 source_id、作者与原设计正文保留，路径和所属专题链接随迁移更新。不安装新钩子、不更改部署配置或进行数据迁移。

## 8. 验证设计与通过条件

下表汇总本专题可独立检查的场景，不替代附件和开发计划中的原 PA/JM 编号，也不登记新的通过结果。回归入口见第 6 节；执行版本、命令、失败和真实环境证据只写入对应 F。

| 场景 | 准备与操作 | 通过条件 |
| --- | --- | --- |
| 合法读写与意图 | 注入限定工作空间，读取、写入和修改本 Session 文件，观察独立文件内容和事件。 | 只访问允许路径；写意图在副作用前完成，最终文件与工具结果一致。 |
| 越界与竞争 | 在受限 Scope 构造绝对路径、父目录、符号链接、兄弟 Session、参数变更及停止竞态；另用可信 host_wide 核对允许的主机路径。 | 受限 Scope 拒绝越界；host_wide 按其授权分支判定，仍不越过 OS 权限；意图失败或停止生效后不派发未开始的工具。 |
| 失败与隔离 | 令记账失败、工具部分完成后取消，并并发运行不同 Agent/Session。 | 已知结果保留，未知效果明确标注，不误删或使用其他 owner 资源。 |

并发、超时和故障场景需控制实际执行顺序并独立观察最终状态或副作用；仅看到返回文案、快照或队列接受不足以判定通过。涉及真实平台、模型、生产存储与部署依赖时，组件验证与真实联调分别记录，不能相互替代。

## 9. 设计风险与已知限制

路径与回调约束不是防御恶意系统命令的完整沙箱；宿主授权、内容分享和 OS 权限仍有各自边界。

原 F 中已经发现的缺陷、未实现项和验证缺口继续在原处维护；本稿只明确本目标成立的前提和边界。若前提或外部协议变化，先核对对应接口和真实消费者，不由文档整理自动扩大能力范围。

## 10. 按日期记录的评审与设计修订

本专题从 [D-20261106-1641-persistent-agent-execution-and-context](../D_20261106_1641_persistent-agent-execution-context/design.md) 原归并范围拆出，继承本页列明的 F 与原设计输入；这项文档关系不表示原阶段已经存在本 D，也不替代 F 中的真实审批或验证事实。

2026-11-06：依据用户“合理拆分、补齐正文并保持代码一致”的授权整理文档范围，明确机制、失败责任和验收条件。此项只确认整理动作的授权，不代表已对本稿逐项设计完成评审；保持 draft，reviewers 为空，不填写批准或交付日期。

### 2026-11-07 生命周期校准

依据用户本次授权，核对[既有开发计划](../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md)中的 PA-14～PA-16 及 [F_14_workspace-file-read](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_14_workspace-file-read.md)、[F_15_tool-intent-before-side-effect](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_15_tool-intent-before-side-effect.md)、[F_16_workspace-file-write](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_16_workspace-file-write.md)，仅校准已有专题的管理阶段。读写 Scope、路径策略和写前意图已有实现与组件证据；原 F 仍保留真实写工具的意图屏障、重启后读回及宿主联合验收缺口，未找到本专题整体交付确认。OS 沙箱和独立来源失效扩展不作为本专题必须补齐的范围。

实际实施已发生，迁入 active，status 为 in-development；等待验收或交付确认不自动等于 on-hold，本次没有新的暂停决定。原作者、created、历史确认和验证事实保留；不补 approved-date、验收日期或评审人。本次未重跑业务测试，也未重新执行平台验收；2026-11-06 的 draft 记录保留为当日事实，当前阶段以 frontmatter 为准。

### 2026-11-07 按代码实现认定交付

用户明确本次交付标准为“只要代码已经实现就算已经交付”。按本 D 当前 scope 核对第 5 节实现和实际装配、调用路径：Workspace 读写 Scope、路径策略、文件访问 Rail 和 TOOL_INTENT 屏障均有实现并装配到 Persistent 执行路径。

据此将本 D 认定为代码已交付，迁入 archive，status 为 shipped；替代本节此前因验收或整体交付确认不足而保持开发阶段的管理判断，原判断及其历史依据保留。archived-date 是本次资产归档管理日期，不追溯原始开发完成日，不补 approved-date 或验收日期。真实平台、浏览器、联调和历史验证缺口继续在原 F/计划中维护，不据 shipped 推断已经验收通过；本次未运行业务测试或平台验收。

## 11. 参考与开发交接

| 原实施标识 | 历史设计输入 | 实际实施与证据 |
| --- | --- | --- |
| F_14_workspace-file-read | [F_14_workspace-file-read.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_14_workspace-file-read.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4) | [F_14 Persistent Agent 按调用授权读取办公空间文件：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_14_workspace-file-read.md) |
| F_15_tool-intent-before-side-effect | [F_15_tool-intent-before-side-effect.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_15_tool-intent-before-side-effect.md#2-%E7%89%B9%E6%80%A7%E6%96%B9%E6%A1%88%E4%B8%8E%E9%AA%8C%E6%94%B6%E8%A6%81%E6%B1%82) | [F_15 Persistent Agent 写操作执行前同步记账意图：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_15_tool-intent-before-side-effect.md) |
| F_16_workspace-file-write | [F_16_workspace-file-write.md](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_16_workspace-file-write.md#%E8%83%8C%E6%99%AF%E4%B8%8E%E7%9B%AE%E6%A0%87) | [F_16 Persistent Agent 按调用授权修改办公空间文件：实施与决策记录](../../../../../openjiuwen/harness/persistent_agent/docs/features/F_16_workspace-file-write.md) |

开发交接以本目标、现行契约、第 5 节权威边界和第 8 节通过条件为依据；需要决策的目标变化先确认。本文不授权功能实现、提交、推送、平台操作或 PR；实际结果和未覆盖范围继续由关联 F 记录。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20261106_1713_jiuwenmate-workspace-and-knowledge/design.md`
- `../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/D_20261106_1713_jiuwenmate-permissions-and-approvals/design.md`


### 原始 F 资料的固定版本

下列固定版本保留原稿的作者、方案及当时的验证记录。正文中的本仓 F 链接用于当前查阅，历史方案按对应版本解释。

- [F_14_workspace-file-read.md · 2. 背景、目标与范围](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_14_workspace-file-read.md#2-%E8%83%8C%E6%99%AF%E7%9B%AE%E6%A0%87%E4%B8%8E%E8%8C%83%E5%9B%B4)。
- [F_15_tool-intent-before-side-effect.md · 2. 特性方案与验收要求](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_15_tool-intent-before-side-effect.md#2-%E7%89%B9%E6%80%A7%E6%96%B9%E6%A1%88%E4%B8%8E%E9%AA%8C%E6%94%B6%E8%A6%81%E6%B1%82)。
- [F_16_workspace-file-write.md · 背景与目标](https://gitcode.com/openJiuwen/agent-core/blob/c6d6994d13dbf6a72b8463491891aca36a41f84e/openjiuwen/harness/persistent_agent/docs/features/F_16_workspace-file-write.md#%E8%83%8C%E6%99%AF%E4%B8%8E%E7%9B%AE%E6%A0%87)。
