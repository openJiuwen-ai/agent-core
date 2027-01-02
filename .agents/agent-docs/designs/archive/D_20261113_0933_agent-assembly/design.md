---
id: D-20261113-0933-agent-assembly
type: D
title: Harness 声明式装配与可选 Rail
slug: agent-assembly
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-13'
updated: '2026-11-13'
domain: harness
modules:
- harness
tags: []
scope: Harness 声明式装配与可选 Rail
files:
- openjiuwen/harness/schema/deep_agent_spec.py
- openjiuwen/harness/factory.py
- openjiuwen/agent_teams/harness/native_harness.py
- openjiuwen/harness/cli/agent/factory.py
- openjiuwen/harness/rails/memory/jiuwen_memory_rail.py
related:
- D-20261109-1431-native-harness-runtime
- D-20261109-1431-protocol-and-providers
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-11-13'
  basis: 本会话用户确认按 agent-core 已实现范围归档；归档日期为本次管理操作，不补录历史审批或验收，原实施和验证记录保留其历史基线。
path_topic: agent-assembly
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
---

# Harness 声明式装配与可选 Rail

## 1. 设计定位与阅读说明

本文依据 agent-core 当前代码补录设计。实施沿革和执行证据见关联 F。 [S_12 Manifest 声明式装配](../../../specs/harness/S_12_manifest-declarative-assembly.md) · [S_15 CLI 与配置](../../../specs/harness/S_15_cli-and-config.md) · [S_04 Rails 契约](../../../specs/harness/S_04_rails-contract.md)

## 2. 总体方案与设计边界

归纳声明式解析、AgentTemplate 资源加载和宿主可选 Rail 注入的共用装配边界。NativeHarness 执行恢复与通用 Provider SPI 继续由各自设计维护。

## 5. 详细设计

### 解析、应用和初始化

注册的声明 provider 把 Spec 与 BuildContext 解析为构件。`apply_deep_agent_parts` 配置目标实例、登记 Tool 和 ToolCard，并把 Rail 排入初始化队列。DeepAgent 与 NativeHarness 复用构件应用，后者在 `_prepare()` 初始化基础 Rail 后装配 AgentTemplate。 [deep_agent_spec.py](../../../../../openjiuwen/harness/schema/deep_agent_spec.py) · [factory.py](../../../../../openjiuwen/harness/factory.py) · [native_harness.py](../../../../../openjiuwen/agent_teams/harness/native_harness.py)

### AgentTemplate 卡片与资源加载

展示入口 `load_agent_template_card` 只读取 manifest，宽松接受缺省的展示字段，并要求 `package_type` 为 `agent_template`。`load_agent_template_package` 严格校验 manifest 及包内路径，解析人设，并组装工具、技能等资源声明的 Spec。原生运行时基于该 Spec 解析扩展构件并挂载。Team NativeHarness 在基础 Rail 初始化后调用 `load_agent_template_spec`，沿用已解析的包内路径。`read_agent_template_card` 和 `aload_agent_template_package` 在工作线程复用各自的同步入口，沿用相同的数据与错误契约。共享 `render_prompt_content` 按语言与参数渲染人设文本。接口与加载阶段见[资源包 S](../../../specs/harness/S_13_resources-packages.md#加载管线)。Team 专家目录和配置快照见[成员登记与启动 D](../D_20261109_2345_member-startup/design.md#51-成员登记与专家模板快照)。 [卡片实现](../../../../../openjiuwen/harness/resources/template_card.py) · [完整包加载](../../../../../openjiuwen/harness/resources/extension_loader.py) · [人设渲染](../../../../../openjiuwen/harness/resources/extension_resolver.py) · [Spec 挂载](../../../../../openjiuwen/harness/deep_agent.py)

### CLI 可选记忆 Rail 接入

CLI 依据 `JIUWEN_MEMORY_ENABLED` 显式真值构造依赖包 provider 与 `JiuwenMemoryRail`，构造异常降级到无该 Rail。Rail 初始化时预检 provider 可用性，首次适用调用再初始化记忆客户端，失败沿现有降级路径。宿主构造 provider 的边界留在 CLI，基础 DeepAgent 只应用传入构件。 [factory.py](../../../../../openjiuwen/harness/cli/agent/factory.py) · [jiuwen_memory_rail.py](../../../../../openjiuwen/harness/rails/memory/jiuwen_memory_rail.py)

## 8. 验证设计与通过条件

用声明的工具和 Rail 对照 DeepAgent 与 NativeHarness 的注册、初始化和模板应用顺序。模拟 CLI 开关关闭、构造失败、provider 不可用和首次初始化失败，确认其它构件仍可用。 [test_cli_jiuwen_memory_rail.py](../../../../../tests/unit_tests/harness/test_cli_jiuwen_memory_rail.py)

另核对 manifest 卡片可在包内资源缺失时读取，完整包加载按声明检查资源，异步读取沿用同步入口的校验。见[卡片用例](../../../../../tests/unit_tests/harness/resources/test_template_card.py)和[完整包加载用例](../../../../../tests/unit_tests/harness/resources/test_loader.py)。

## 10. 评审与设计修订

本次登记为补录草案。历史审批和验收事实以可追溯记录为准。

## 11. 参考与交接

- 实施记录 [DeepAgent 装配体系归一到纯声明式 manifest](../../../feature-impl/F_20260604_declarative-harness-assembly.md)。
- 实施记录 [F_22 AgentTemplate 卡片与异步加载器](../../../feature-impl/F_20261020_agent-template-card-and-async-loader.md#决策)。
- 实施记录 [F_22 CLI 挂载 JiuwenMemoryRail 与启用开关](../../../feature-impl/F_20261015_cli-jiuwen-memory-rail-mount-and-switch.md)。
- 关联设计 [NativeHarness 执行与恢复](../D_20261109_1431_native-harness-runtime/design.md)。
- 关联设计 [Harness 协议与 Provider 扩展](../D_20261109_1431_harness-protocol-and-providers/design.md)。
