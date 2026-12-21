---
id: D-20261110-2146-tiny-agent
type: D
title: Team Tiny Agent 执行与生命周期
slug: tiny-agent
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-10'
updated: '2026-11-10'
archived-date: '2026-11-10'
domain: core
modules:
- agent-teams
tags:
- tiny-agent
- native-harness
- structured-output
scope: Team Tiny Agent 的构造、单次执行、多轮对话、结构化输出及团队持有边界
related: []
files: []
path_topic: tiny-agent
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team Tiny Agent 执行与生命周期

## 1. 设计定位与阅读说明

Tiny Agent 为标题、摘要和轻量对话提供原生 Python 调用入口。它以 `DeepAgentSpec` 装配 `NativeHarness`，按调用方式决定是否保留对话上下文。本文根据当前代码与 F_45 补记已实现范围。实际实施与历史验证由 F_45 保存。

## 2. 背景、目标与范围

团队内的轻量模型任务需要独立的提示词和输出约束。Tiny Agent 支持调用方临时持有，也支持团队按名缓存。一次性执行与多轮对话共享构造配置，各自管理 Harness 和 Session。范围包括模型解析、结构化提交与重试、团队缓存和清理。SwarmFlow 的意图分类规则、失败降级及流程控制归其现有设计维护。

## 3. 设计约束、假设与待决问题

- [Agent Teams 概览](../../../architecture/agent-teams/overview.md)与 [Team Agent Architecture S](../../../specs/agent_teams/S_02_team-agent-architecture.md)维护团队装配与运行资源的职责。
- `run()` 和 `chat()` 复用 [NativeHarness 执行与恢复 D](../D_20261109_1431_native-harness-runtime/design.md)定义的执行入口。Tiny Agent 自己管理调用级和对话级的持有边界。
- 团队缓存属于当前 `TeamInfra` 实例。其配置可随 `TeamAgentSpec` 序列化，多轮运行状态随活跃 Harness 保留。

## 4. 总体方案与设计取舍

```mermaid
flowchart LR
    Factory[Python 工厂或团队按名获取] --> Tiny[TinyAgent 持有 Spec]
    Tiny -->|run 每次构造| Temp[临时 NativeHarness 与调用内 Session]
    Tiny -->|chat 首次构造| Chat[复用的 NativeHarness 与对话 Session]
    Temp -->|调用结束| Dispose[释放临时资源]
    Chat -->|aclose 或团队清理| Close[释放对话资源]
```

箭头表示构造和清理责任。

| 取舍 | 依据与代价 |
| --- | --- |
| 单次执行与多轮对话持有独立的 Harness | `run_once()` 要求 supervisor 未启动，而 `chat()` 依赖 supervisor 推进。单次调用承担构造成本，对话实例保留运行上下文。 |
| 团队按键保存多个 Tiny Agent | 各名称独立声明模型、提示词和默认 schema。同名复用限于当前 `TeamInfra`。 |
| 结构化结果通过提交工具获取 | 工具校验提交参数，Rail 在提交成功后结束当前 ReAct 轮。缺少有效提交时补发提醒，耗尽尝试后返回错误。 |

## 5. 详细设计

### 5.1 构造、模型和默认能力

`create_tiny_agent()` 用调用方提供的 resolver 将 `model_name` 解析为 `TeamModelConfig`，无法解析时报配置错误。团队 resolver 由 `AgentConfigurator` 从团队模型池建立，无指定索引时取匹配组的首项。标题和摘要预设通过同一工厂设置提示词和默认 schema。一站式辅助函数使用异步上下文管理并返回文本字段。

工厂生成的 Spec 使用调用方提示词，关闭默认提示词段、workspace 自动创建、系统操作和读图多模态探测。它只在结构化调用中临时提供提交工具，默认关闭 `SecurityRail` 自动装配，可显式开启。直接向 `TinyAgent` 传入 Spec 时，由调用方负责保持所需的最小配置。[构造工厂](../../../../../openjiuwen/agent_teams/tiny_agent.py) · [团队 resolver](../../../../../openjiuwen/agent_teams/agent/agent_configurator.py)

### 5.2 单次执行与调用内重试

`run()` 为每次调用派生 Spec，卡片 ID 在基础 ID 后拼接实例内序号，并创建临时 `NativeHarness` 与调用内 Session。该 Session 在调用内新建，未经 `pre_run()` 即传给 `run_once()`。`NativeHarness` 和 `DeepAgent.invoke()` 视它为调用方提供的 Session，跳过自有 Session 的 `pre_run()` / `post_run()` 路径。`run_once()` 绕过 supervisor，直接调用 `DeepAgent.invoke()`，后者可按配置及运行条件进入任务循环。临时 Harness 与 Session 均独立于已有 `chat()` 对话。

结构化调用将 `StructuredOutputTool` 放入调用级 Spec，并装配 `StructuredOutputFinishRail`。若模型没有有效提交，同一 Harness 和 Session 内仅追加提醒，重新挂载原提交工具，以补偿 `run_once()` 在调用 `invoke()` 后清理的本实例有状态工具。一次调用最多尝试三次，包含首次执行。`run_once()` 抛出的异常直接传播，漏交补偿只处理返回后尚未捕获有效提交的情况。执行进入重试循环后，退出时先尝试关闭 Session 流，再尝试释放临时 Harness。下次 `run()` 独立构造。[单次调用](../../../../../openjiuwen/agent_teams/tiny_agent.py) · [运行与清理入口](../../../../../openjiuwen/agent_teams/harness/native_harness.py)

### 5.3 多轮对话、结果和资源边界

`chat()` 首次调用 `NativeHarness.start()`，由 Harness 创建并 `pre_run()` 对话 Session，然后订阅状态和回合事件。后续调用复用该 Harness 和 Session。实例内锁覆盖启动、发送、等待和临时工具卸载。`send(immediate=False)` 提交输入，每次尝试等 Harness 回到 `IDLE` 才取结果。回合回调保留这次尝试中最后一个 `finished` 的结果。若期间收到 `failed`，本次 `chat()` 报执行错误并退出漏交重试。

结束 Rail 随对话 Harness 挂载。带有效 schema 的 `chat()` 在开始发送前通过 `add_ability()` 注册一次有状态提交工具。同次调用的漏交提醒沿用该工具和对话 Session，最多三次尝试。调用退出时在 `finally` 中按名调用 `remove_ability()`，移除能力卡片及该实例拥有的工具资源。

每次调用的 schema 优先，省略或传 `None` 时使用实例默认值。无有效 schema 返回文本。有 schema 时，`structured_output` 以 DIRECT 暴露。有效提交的参数经校验后存到工具实例，结束 Rail 请求结束当前 ReAct 轮。JSON Schema 返回校验后的字典，Pydantic schema 返回模型实例。参数校验失败不会触发强制结束，模型可按工具错误在轮内纠正。轮后仍无有效提交时才进入补偿尝试，尝试耗尽则报团队执行错误。[结构化提交](../../../../../openjiuwen/agent_teams/tools/structured_output_tool.py) · [工具注册与卸载](../../../../../openjiuwen/core/single_agent/ability_manager.py) · [schema 转换](../../../../../openjiuwen/agent_teams/workflow/engine/schema.py)

### 5.4 团队缓存与退出

`TeamAgentSpec.tiny_agents` 用字典声明按名访问的配置。`get_tiny_agent()` 先查当前 `TeamInfra`，未声明的名称返回 `None`。首次访问已声明条目时解析配置并缓存 Tiny Agent，实际 Harness 按 `run()` 或 `chat()` 的入口创建。字典键用于缓存，配置中的 `name` 用于 AgentCard。Tiny Agent 由 Python 代码调用，不占用团队名册或成员运行时条目。

`aclose()` 尝试 `dispose()` 对话 Harness 并清除其引用。正常释放会停止 supervisor、关闭输出流，并对 Harness 持有的 Session 执行 `post_run()`。异步上下文退出调用 `aclose()`。直接关闭 Tiny Agent 时，团队缓存中的包装实例仍可被按名取出，下一次 `chat()` 会创建新的对话 Harness 和 Session。

`pause_coordination()` 不调用 `_dispose_tiny_agents()`，仍存活的 `TeamInfra` 保留缓存。`stop_coordination()` 在协调停止返回后清理。`shutdown_self()` 在处理退场状态之后、关闭成员流之前清理。清理逐个尝试 `aclose()`，普通异常记日志，随后清空当前 `TeamInfra` 的缓存。多轮上下文随对话 Harness 存活，跨实例或进程重建会重新开始。[团队蓝图](../../../../../openjiuwen/agent_teams/schema/blueprint.py) · [缓存和清理](../../../../../openjiuwen/agent_teams/agent/team_agent.py)

## 6. 影响面与实施设计

| 实施单元 | 责任 | 验证 |
| --- | --- | --- |
| 工厂与预设 | 解析模型，保持最小装配，提供标题和摘要入口 | V-01 |
| 两种执行入口 | 隔离单次调用，保持多轮对话，统一结构化结果和失败边界 | V-02、V-03 |
| 团队持有 | 按键惰性构造、复用、关闭和清理 | V-04 |

## 7. 兼容与迁移

保留 F_45 的历史表述和验证证据。F_45 使用“单轮无状态”描述 `run()`。当前代码在相邻 `run()` 调用之间隔离运行态，单次调用内仍可能进入任务循环，结构化重试会复用调用内的 Session。共享的结构化提交工具和结束 Rail 由 Team 工具层维护。

## 8. 验证设计与通过条件

| 编号 | 场景与通过条件 | 验证入口 |
| --- | --- | --- |
| V-01 | 解析存在和缺失的模型名，核对默认能力配置和显式 SecurityRail 开关。标题和摘要预设通过同一工厂返回文本。 | [Tiny Agent 用例](../../../../../tests/unit_tests/agent_teams/test_tiny_agent.py) |
| V-02 | 连续两次 `run()` 使用独立卡片与 Harness。一次调用内模拟漏交再成功，核对同一 Session、重新挂载、关闭流及释放；持续漏交达到上限后报错。 | [单次调用用例](../../../../../tests/unit_tests/agent_teams/test_tiny_agent.py) · [NativeHarness Session 用例](../../../../../tests/unit_tests/agent_teams/harness/test_run_once.py) |
| V-03 | 连续 `chat()` 复用 Harness。比较文本、JSON Schema 与 Pydantic 返回，核对无效提交后的纠正、漏交重试与临时工具卸载。 | [多轮调用用例](../../../../../tests/unit_tests/agent_teams/test_tiny_agent.py) · [提交工具用例](../../../../../tests/unit_tests/agent_teams/tools/test_structured_output_tool.py) |
| V-04 | 核对未声明名称返回空值、同键复用、不同键各自持有及清理后缓存为空。按调用入口核对暂停保留和停止、关闭时清理的顺序。 | [缓存与清理用例](../../../../../tests/unit_tests/agent_teams/test_tiny_agent.py) · [团队生命周期](../../../../../openjiuwen/agent_teams/agent/team_agent.py) |

## 9. 设计风险与已知限制

`chat()` 只在 `IDLE` 状态回调中兑现本次等待。取消调用方等待不会主动中止 Harness 上的回合。`aclose()` 不获取对话锁，停止 Harness 可直接进入 `TERMINATED`。调用方应让在途对话结束后再关闭。实例内序号用于区分同一 Tiny Agent 的多次 `run()`，基础卡片 ID 的命名仍由构造方确定。

## 10. 按日期记录的评审与设计修订

2026-11-10 按本会话确认的补建范围整理草案。F_45 保留历史实施和验证记录。

2026-11-10 本会话用户确认正文，按当前代码已实现的范围归档。

## 11. 参考与交接

- 直接实施与历史验证见 [F_45 Tiny Agent（F_20261107_1732_agent-teams-tiny-agent）](../../../features/agent_teams/F_45_tiny-agent.md)。
- SwarmFlow 意图识别仅作背景。它用已经解析的模型配置直接构造 Tiny Agent，调用 `run()` 获取结构化分类结果。分类与降级由 [SwarmFlow 运行态控制意图](../D_20260815_swarmflow-runtime-control-intents/design.md#51-early-return-触发tinyagent-独立-intent-分类)维护。[分类调用点](../../../../../openjiuwen/agent_teams/workflow/backends/avatar_session_backend.py)
- 后续调整入口、重试或清理时，按第 8 节检查对应边界，将实施经过和验证结果保留在实施记录。
