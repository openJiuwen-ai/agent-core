---
id: D-20261113-0933-experience-bank
type: D
title: TTSE 经验库写入与按需检索
slug: experience-bank
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-13'
updated: '2026-11-13'
domain: memory
modules:
- ttse
tags: []
scope: TTSE 经验库写入、按需检索与关闭时的写入权交接
files:
- openjiuwen/agent_evolving/ttse/stores.py
- openjiuwen/agent_evolving/ttse/config.py
- openjiuwen/agent_evolving/ttse/render.py
- openjiuwen/agent_evolving/ttse/consult.py
- openjiuwen/harness/rails/evolution/ttse_rail.py
related:
- D-20261111-1704-ttse-plugin-lifecycle
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-11-13'
  basis: 本会话用户确认按 agent-core 已实现范围归档；归档日期为本次管理操作，不补录历史审批或验收，原实施和验证记录保留其历史基线。
path_topic: ttse-experience-bank
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
related_pending:
- jiuwenswarm/D-20261123-1040-plugin-runtime-lifecycle
related_note: 这些专题原稿的身份已核实，待配套专题落地后补正式 related；本次仅保留可独立核验的当前关联。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
---

# TTSE 经验库写入与按需检索

## 1. 设计定位与阅读说明

本文依据 agent-core 当前代码补录设计。实施沿革和执行证据见关联 F。 [TTSE 经验库容量与写入契约](../../../specs/agent_evolving/S_01_ttse-bank.md)

## 2. 总体方案与设计边界

两份 F 原有无独立设计的判断保留在历史元数据。本 D 归纳现行经验库数据流，并维护关闭时的后台写入收尾。通用文件 Rail 的装配与注册回滚见[文件 Rail D 的构造与部分失败](../D_20261111_1704_ttse-plugin-lifecycle/design.md#51-构造与部分失败)。

## 5. 详细设计

### 经验写入与检索分开

FACT 和 TIP 分别维护经验记录。写入仍执行相应的去重、合并与持久化；经验库存储不使用早期 `max_facts`、`max_tips` 的条数裁剪。`consult_top_k`、`consult_max_rules`、`consult_max_chars` 只约束检索或返回范围。 [stores.py](../../../../../openjiuwen/agent_evolving/ttse/stores.py) · [config.py](../../../../../openjiuwen/agent_evolving/ttse/config.py)

### 目录提示与经验消费

`ttse_consult` 按类目和 query 取回经验，支持全库检索。当前目录提示在非琐碎任务且目录有适用类目时要求先检索，没有适用类目或目录为空时允许直接执行。历史 F 的每次使用 Skill 前必须检索是当时的提示词取舍，当前代码未实施工具调用门禁。 [render.py](../../../../../openjiuwen/agent_evolving/ttse/render.py) · [consult.py](../../../../../openjiuwen/agent_evolving/ttse/consult.py)

### 关闭与写入权交接

1. **停止调度。** `begin_close()` 置关闭标记，阻止新归纳和 dream 调度，并跳过模型调用前的 TTSE 注入回调。在途工作继续收尾。`aclose()` 校验等待参数后也会置该标记。已注册的 `ttse_consult` 仍可执行并更新注入元数据。需要交接写入者时，宿主须停止向旧实例投递新的检索，并等在途检索完成后再开始异步排空。 [关闭门控](../../../../../openjiuwen/harness/rails/evolution/ttse_rail.py) · [检索与元数据标记](../../../../../openjiuwen/agent_evolving/ttse/consult.py)
2. **两段等待。** `aclose(timeout=10.0, grace_timeout=5.0)` 等待未完成的归纳任务、已有 dream 任务和检索注入元数据刷新。首段默认等 10 秒，若仍有待完成任务，再给最多 5 秒宽限。两段参数都必须非负。等待预算约束任务排空，后续清理目录附件在这两个等待窗口之外执行。
3. **超时重试。** 宽限后若仍有待完成任务或归纳句柄，抛出 `TimeoutError`，保留关闭状态、在途句柄和等待器。再次调用 `aclose()` 会复用已有等待器和元数据刷新任务，并重新应用本次的两段等待预算。存储可能在线程中写盘，取消协程等待无法终止线程写入。
4. **写入者切换。** 在 `aclose()` 成功返回前，宿主保留旧 Rail 及其依赖，推迟卸载和替代写入者的启用。待跟踪任务退出后，关闭路径清理任务引用及该 Rail 跟踪的会话 `ttse_catalog` 附件，再由宿主完成解绑和切换。同步卸载拆除工具和提示资源，宿主须在卸载前显式完成异步排空。关闭通过以跟踪任务已退出、附件清理已完成为准。归纳任务失败可记录日志，已完成任务的异常会被取出，关闭返回本身不能用来确认每次写盘都成功。

[TTSE 关闭实现](../../../../../openjiuwen/harness/rails/evolution/ttse_rail.py) · [存储线程与元数据刷新](../../../../../openjiuwen/agent_evolving/ttse/stores.py)

## 8. 验证设计与通过条件

准备去重写入、超过旧上限的独立记录以及小的检索返回上限。核对存储无旧条数裁剪，返回仍受上限约束；有、无适用类目及空库时核对当前提示和工具行为。 [test_ttse_core.py](../../../../../tests/unit_tests/agent_evolving/ttse/test_ttse_core.py)

让归纳和 dream 任务跨过两段等待，核对超时后仍持有句柄且拒绝新调度。放行原任务后重试，确认关闭成功、任务引用被清除，附件清理限于该 Rail 跟踪的会话目录。[TTSE 关闭用例](../../../../../tests/unit_tests/harness/rails/evolution/test_ttse_close.py)。

## 10. 评审与设计修订

本次登记为补录草案。历史审批和验收事实以可追溯记录为准。

2026-11-13，将 TTSE 关闭与写入权交接集中到本设计。历史插件适配的实施归属和验证范围见[TTSE 插件实施 F 的验证与交接](../../../features/F_20261027_1810_ttse-plugin-runtime.md#验证与交接)。

## 11. 参考与交接

- 实施记录 [TTSE 经验检索前置提示词约束](../../../features/F_20261029_1036_ttse-consult-prerequisites.md)。
- 实施记录 [移除 TTSE 经验库条数上限](../../../features/F_20261031_1022_ttse-unbounded-bank.md)。
- 通用装配与回滚见[文件 Rail D 的构造与部分失败](../D_20261111_1704_ttse-plugin-lifecycle/design.md#51-构造与部分失败)。插件适配的历史验证见[TTSE 插件实施 F 的验证与交接](../../../features/F_20261027_1810_ttse-plugin-runtime.md#验证与交接)。
