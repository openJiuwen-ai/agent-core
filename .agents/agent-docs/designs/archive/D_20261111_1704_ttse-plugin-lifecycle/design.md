---
id: D-20261111-1704-ttse-plugin-lifecycle
type: D
title: TTSE 文件 Rail 装配与关闭
slug: ttse-plugin-lifecycle
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-11'
updated: '2026-11-13'
domain: harness
modules:
- harness
- ttse
tags: []
scope: 文件 Rail 的通用构造、绑定及注册失败回滚，附 TTSE 关闭交接入口
related:
- D-20261113-0933-experience-bank
files: []
module_note: Harness 负责文件 Rail 构造与绑定，TTSE 负责后台任务关闭与写入安全。按 Harness 入口命名。
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-11-13'
  basis: 本会话用户确认按 agent-core 已实现范围归档；归档日期为本次管理操作，不补录历史审批或验收，原实施和验证记录保留其历史基线。
path_topic: ttse-plugin-lifecycle
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
related_pending:
- jiuwenswarm/D-20261123-1040-plugin-runtime-lifecycle
related_note: 这些专题原稿的身份已核实，待配套专题落地后补正式 related；本次仅保留可独立核验的当前关联。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
---

# TTSE 文件 Rail 装配与关闭

## 1. 设计定位与阅读说明

本文维护文件 Rail 的通用装配与回滚。TTSE 作为使用该接口的插件，其关闭与写入权交接由经验库 D 维护。

## 2. 背景、目标与范围

文件插件需要运行时提供的模型、路径或其他服务句柄。Core 提供同步上下文构造接口。外部宿主的包版本、租约、事务和发布验证各自维护。

## 3. 设计约束、假设与待决问题

运行句柄通过 `BuildContext` 提供。文件 provider 仍兼容普通类构造。参见 [资源包 S](../../../specs/harness/S_13_resources-packages.md)和 [Rails S](../../../specs/harness/S_04_rails-contract.md)。

## 4. 总体方案与设计取舍

文件 provider 优先调用类的同步上下文工厂，否则沿用普通构造。Binder 注册 Rail 并清理部分失败。

## 5. 详细设计

### 5.1 构造与部分失败

`harness.rail.file` 消费文件路径、类名和构造参数。类提供可调用的 `from_plugin_context` 时，provider 传入剩余参数和原上下文。其他类沿用 `rail_cls(**params)`。工厂必须同步返回 `AgentRail`。若返回可等待对象，provider 拒绝该结果，并先关闭尚未执行的协程对象。 [文件 Rail provider](../../../../../openjiuwen/harness/manifest/meta_elements.py)

Binder 按 Rail 类名拒绝重复绑定，注册成功后才记录 `ResourceRef`。注册过程中抛错时，Binder 先尝试注销当前实例，清理初始化已经产生的工具和回调副作用。扩展热装配捕获普通异常后，再按逆序解绑此前已记录的资源。该回滚按资源绑定引用运行，TTSE 写入者切换仍需走 §5.2 引用的异步排空流程。 [绑定回滚](../../../../../openjiuwen/harness/extension_binder.py)

### 5.2 TTSE 关闭与交接

TTSE 在宿主卸载或切换写入者前的关闭顺序、超时和重试条件见[经验库 D 的关闭与写入权交接](../D_20261113_0933_ttse-experience-bank/design.md#关闭与写入权交接)。

## 6. 影响面与实施设计

Harness 维护通用文件 Rail 构造、绑定与回滚。卸载方按插件自己的生命周期接口完成交接。

## 8. 验证设计与通过条件

覆盖旧构造兼容、上下文透传、拒绝异步或错误类型，以及部分初始化清理。见[文件 Rail 用例](../../../../../tests/unit_tests/harness/resources/test_file_rail_context.py)。TTSE 关闭的通过条件见[经验库 D 的验证章节](../D_20261113_0933_ttse-experience-bank/design.md#8-验证设计与通过条件)。

## 9. 设计风险与已知限制

历史回归针对 F 中记录的源码和环境。发布制品与宿主锁定依赖的联合运行需要另有证据。

## 10. 按日期记录的评审与设计修订

原仓外资料正文当前不可读。本次按现有代码和历史 F 补录，保留原验证范围及记录。

2026-11-13，关闭细节转由经验库 D 维护，历史实施记录和验证范围沿用原关联 F。

## 11. 参考与交接

- 直接实施 [TTSE 插件构造上下文与关闭生命周期 F](../../../features/F_20261027_1810_ttse-plugin-runtime.md)。
- 经验库存储规则由 [TTSE Bank S](../../../specs/agent_evolving/S_01_ttse-bank.md)维护。

### 关联设计补充

- TTSE 关闭与卸载交接见[经验库 D 的关闭与写入权交接](../D_20261113_0933_ttse-experience-bank/design.md#关闭与写入权交接)。
