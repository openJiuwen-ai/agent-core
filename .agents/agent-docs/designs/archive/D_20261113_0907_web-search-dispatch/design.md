---
id: D-20261113-0907-web-search-dispatch
type: D
title: Harness Web 检索配置与派发
slug: web-search-dispatch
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
scope: Harness Web 检索配置与派发
related: []
files:
- openjiuwen/harness/tools/web
- openjiuwen/harness/deep_agent.py
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-11-13'
  basis: 本会话用户确认按 agent-core 已实现范围归档；归档日期为本次管理操作，不补录历史审批或验收，原实施和验证记录保留其历史基线。
path_topic: web-search-dispatch
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
---

# Harness Web 检索配置与派发

## 1. 设计定位与阅读说明

本文按 agent-core 当前代码补记任务级 Web 检索参数与付费搜索派发的设计。调用方为任务构造 Web 工具实例，工具按实例与环境配置决定代理和搜索范围。付费 provider 的可用集合既用于建卡，也在调用时重新读取。当前接口和配置见 [Tools Contract S](../../../specs/harness/S_05_tools-contract.md#任务级-web-配置)。

## 2. 背景、目标与范围

多个任务共享一个进程，需要分别指定代理和来源。付费搜索的已配置 provider 也会在工具卡片创建后发生变化。目标是使任务级设置随实例传递，并让工具卡片、派发和回退各自使用正确时点的配置。

范围包括 FreeSearch、PaidSearch、Fetch 的实例级代理，免费搜索引擎选择和来源过滤，以及付费 provider 的注册、派发和卡片刷新。Browser 子代理执行、检索质量和预算策略、外部搜索服务的可用性各由现有实现与规约维护。

## 3. 设计约束、假设与待决问题

- [DeepAgent 架构 S](../../../specs/harness/S_02_deep-agent-architecture.md)维护配置和运行时入口。[Tools Contract S](../../../specs/harness/S_05_tools-contract.md)维护 provider、环境键和兼容语义。
- 来源约束适用于可采用的候选和响应。对实际网络连接有严格限制的调用方需由网络层实施策略。
- 注册与建卡按非空白 key 判断可配置性，凭据有效性、服务可达性和配额由请求结果反映。

## 4. 总体方案与设计取舍

```mermaid
flowchart LR
    A["任务构造参数"] --> B["FreeSearch、PaidSearch、Fetch 实例"]
    B --> C["共享 HTTP transport"]
    D["当前 provider 配置"] --> E["付费工具注册与建卡"]
    D --> F["付费请求派发"]
    E --> G["DeepAgent 配置热更新"]
    F --> C
```

- **用实例参数传递任务差异。** 历史 F_01 排除了临时改进程环境的做法，因为并发任务会读取同一环境。实例缺省时继续使用既有环境配置。
- **卡片展示已配置能力，执行重读 key。** 已知 provider 失去 key 时，排队请求仍可使用当前候选。未知名称尽早返回输入错误。已配置显式选择和有效环境偏好保持单 provider 语义。
- **付费卡片按内容更新。** 同 ID 的付费卡片可能包含已变化的 provider 枚举和文案。提交新工具列表时替换内容变化的卡片及其资源，其他工具沿用同 ID 规则。

## 5. 详细设计

### 5.1 任务代理与来源

代理优先级为实例 `proxy_url`、`WEB_PROXY_URL`、`FREE_SEARCH_PROXY_URL`，随后按 `NO_PROXY` 判断是否绕过。共享 HTTP transport 负责代理认证和超时。请求已经传入解析后的代理时，代理故障直接返回。未传入代理且环境代理连接失败时，transport 可用剩余时间关闭环境代理重试。任务实例配置不会修改进程环境。 [代理解析](../../../../../openjiuwen/harness/tools/web/_common.py) · [HTTP transport](../../../../../openjiuwen/harness/tools/web/_http.py)

FreeSearch 的 `enabled_engines` 控制该实例的通用引擎，`None` 沿用环境配置，空列表关闭通用引擎。允许来源命中国内学术范围时，使用百度学术、百度网页、知网和万方这一组入口，并保留域名与检索预算约束。默认工厂的注册规则仍读取环境。FreeSearch 按主机名和子域过滤候选。Fetch 在请求前检查初始地址、响应后检查最终地址，并在受限模式关闭 Jina Reader 回退。PaidSearch 只消费任务代理，来源过滤属于 FreeSearch 与 Fetch。 [免费搜索](../../../../../openjiuwen/harness/tools/web/free_search.py) · [抓取](../../../../../openjiuwen/harness/tools/web/fetch_webpage.py) · [默认工具工厂](../../../../../openjiuwen/harness/tools/web/__init__.py)

### 5.2 付费 provider 派发

卡片描述与 `provider` 枚举由 `auto` 和建卡时配置的 provider 组成。空白 key 视为缺失。调用入口校验名称后重新读取 key 集合。

| 调用条件 | 派发结果 |
| --- | --- |
| 无已配置 key | 请求前返回配置错误。 |
| 显式指定已配置 provider | 仅尝试指定项。 |
| `auto` 命中有效环境偏好 | 仅尝试该项。 |
| `auto` 无有效偏好，或指定的已知 provider 已被移除 | 按 `perplexity → bocha → jina → serper` 顺序尝试本次调用开始时的已配置候选。每次尝试前重查 key，跳过刚移除的候选。 |
| 未知 provider 名 | 返回输入错误。 |

多候选派发遇到请求失败或空结果时继续下一项，返回第一个含可用正文或 URL 的结果。后续才新增的 provider 由下一次调用重新纳入候选。 [配置读取](../../../../../openjiuwen/harness/tools/web/_common.py) · [派发实现](../../../../../openjiuwen/harness/tools/web/paid_search.py)

### 5.3 卡片与配置热更新

宿主重建卡片并通过 `DeepAgent.configure()` 提交新的工具列表。对其管理的 `paid_search`，内容变化时更新同 ID 卡片和内建资源，内容不变时复用。只轮换同一 provider 的 key 时可复用原卡片，调用读取新 key。移除全部 key 后，带工具列表的热配置过滤并移除旧的受管付费工具。`config.tools=None` 跳过卡片同步，已有注册在调用时仍按当前配置判断。 [热更新](../../../../../openjiuwen/harness/deep_agent.py)

## 6. 影响面与实施设计

| 实施单元 | 责任与验证入口 |
| --- | --- |
| 任务级 Web 配置 | 工具构造参数、实例作用域、HTTP 代理和 FreeSearch / Fetch 的来源控制，对应 F_01。 |
| 付费 provider 与卡片刷新 | provider 读取、双语卡片、调用派发、同 ID 热更新及无 key 处理，对应 F_02。 |

配置及工具契约继续由 Tools Contract S 维护。

## 7. 兼容与迁移

默认工厂继续按环境开关和 key 注册工具，未指定任务代理时保留既有环境回退。付费搜索保留 `auto`、已知 provider 名及旧环境变量入口。旧卡片已发出的已知 provider 请求在配置变更后仍按调用时配置处理。

## 8. 验证设计与通过条件

| 场景 | 通过条件 |
| --- | --- |
| 并发任务各有代理和来源 | 以模拟 transport 分别观察各实例收到的代理、允许域和引擎，任务设置互不串用，进程环境保持原值。 |
| 来源受限 | 检查 FreeSearch 候选过滤、Fetch 初始和最终地址判断，以及受限模式下跳过 Reader 回退。 |
| provider 被移除或密钥为空 | 模拟排队期间改配置，确认未知名称报错，已移除的已知名称按当前候选回退，刚移除的后续候选被跳过。显式已配置选择保持单项。 |
| 同 ID 卡片更新 | 重建并提交工具列表后，变化的付费卡片更新枚举、描述和内建资源，未变化的卡片复用；移除全部 key 后验证注册或调用的对应路径。 |

既有检查入口为 [Web 工具测试](../../../../../tests/unit_tests/harness/tools/web/test_web_tools_v2.py)和[付费配置测试](../../../../../tests/unit_tests/harness/tools/web/test_paid_search_configuration.py)。历史 F_01 记录了新增用例和当时未运行的情况，实际结果以两份 F 保存的证据为准。

## 9. 设计风险与已知限制

HTTP 自动重定向可能先访问域外主机，随后因响应最终地址超出范围而拒绝结果。配置非空 key 仅代表可尝试调用，真实代理联网、外部服务可用性及配额独立于上述配置校验。

## 10. 按日期记录的评审与设计修订

本文依据当前代码补录。历史审批和验收日期无可核实记录。

## 11. 参考与交接

- 直接实施 [Harness F_01 任务级 Web 检索](../../../feature-impl/F_20260908_task-scoped-web-research.md)。
- 直接实施 [Harness F_02 付费搜索 provider 配置](../../../feature-impl/F_20260909_configured-paid-search.md)。
