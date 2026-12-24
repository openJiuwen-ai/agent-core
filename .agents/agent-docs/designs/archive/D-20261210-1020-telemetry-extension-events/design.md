---
type: D
id: D-20261210-1020-telemetry-extension-events
title: 遥测 Event 与 Ops 扩展设计
slug: telemetry-extension-events
status: shipped
stage: archive
author: zhanglongmin
author_email: zhanglongmin@huawei.com
reviewers: [alan_cheng]
created: 2026-12-10
updated: 2026-12-22
archived-date: 2026-12-22
domain: observability
modules: [core/events, extensions/observability]
files: []
tags: [telemetry, events, ops]
scope: 结构化分析事件与功能使用结果的记录、处理和提交
related: [SDD-0022]
---

# 遥测 Event 与 Ops 扩展设计

## 1. 背景与目标

插件需要记录两类信息。例如，审核插件在开始审核时记录所选模式，审核结束时标记成功、降级或失败。前者便于逐条分析，后者便于按功能统计使用次数和结果分布。

当前 Core 已提供 EventBus 和通过 `ops.build` 装配的 Ops。Team 和单 Agent 已共用一套观测基础设施，现有运行时主要管理 Trace。本文新增一条面向插件的结构化记录入口，由共享观测模块提供提交能力。

本期交付插件主动调用的两个 Ops、对应 Event 和 Logs 导出。框架内的模型请求、工具执行和上下文压缩继续使用现有观测入口。内部业务代码可复用遥测发起入口，具体上报点按业务分析需求逐项接入。例如，需要统计实际应用降级摘要的压缩次数时，在压缩结果提交后上报一次 `mark`。

Claude Code Mods 提供 `$.telemetry.log`、`$.telemetry.mark` 以及同名 Event。两个接口各提交一条记录，默认发往 Anthropic 的产品分析后端。`log` 可指定 `to: "collector"`，`mark` 固定走产品分析通道，用 `ok`、`sad`、`bad` 区分结果。本设计沿用单条记录、结果分类和受限属性的语义，两个 Ops 的导出目的地统一由宿主配置。 [Claude Code telemetry Mod](https://github.com/anthropics/claude-code/blob/main/mods/telemetry/README.md) · [接口类型](https://github.com/anthropics/claude-code/blob/main/mods/telemetry/types/index.d.ts)

## 2. 公共契约

| Event | Ops | 输入 | 默认行为 |
| --- | --- | --- | --- |
| `telemetry.log` | `await ops.telemetry.log(event_name, *, props=None)` | `TelemetryLogInput(event_name, props)` | 提交一条具名分析记录 |
| `telemetry.mark` | `await ops.telemetry.mark(feature, *, kind, reason=None, props=None)` | `TelemetryMarkInput(feature, kind, reason, props)` | 提交一次功能使用结果 |

- `event_name` 是调用方为观测记录指定的稳定名称，例如 `task_submitted_for_review`。框架事件类型固定为 `telemetry.log`，Handler 可用 `{"event_name": "task_submitted_for_review"}` 筛选上报记录。
- `feature` 是功能的稳定名称，例如 `report_check`。插件身份单独标记，同名记录可以按来源区分。
- `kind` 取 `ok`、`sad` 或 `bad`，分别表示成功、降级或失败。降级和失败必须提供稳定的 `reason` 枚举值，例如 `optional_check_unavailable` 或 `timeout`。成功时省略 `reason`。
- `props` 是可选的补充信息，例如用 `review_mode` 记录审核发生在自主模式还是调度模式，供观测后端查询和分组。它随记录提交，可在 Handler 中读取，不参与 Pattern 匹配。`props` 是有界的键值映射，支持布尔值、有限数值和显式枚举选项。字符串选项携带 `value` 与 `choices`，校验值在有限候选集内。为控制单条记录的体积和校验开销，上限暂定为 20 个属性、每个选项最多 32 个候选、名称和选项各最多 64 个字符。枚举属性通过校验后，仅将 `value` 写入遥测记录，`choices` 不随记录导出。
- 两个 Ops 和 Event 都以 `None` 为正常返回。Logs 开启时，参数不合法使用框架现有输入校验错误。调用方可以等待本地处理结束，远端到达情况由观测后端跟踪。

Pattern 精确匹配，多字段按 AND 组合。空 Pattern 匹配该类型的全部合法输入。未知字段和非法枚举值不匹配。

| Event | Pattern 字段 |
| --- | --- |
| `telemetry.log` | `event_name` |
| `telemetry.mark` | `feature`、`kind` |

## 3. 调用链与模块职责

```mermaid
sequenceDiagram
    participant Caller as 业务入口 / 插件
    participant Ops as ops.telemetry
    participant Bus as EventBus
    participant Handler as 匹配的 Handler 链
    participant Core as CORE
    participant Backend as 遥测记录后端

    Caller->>Ops: await ops.telemetry.log(...) 或 await ops.telemetry.mark(...)
    Ops->>Ops: 检查总线后端绑定和 Logs 开关
    alt 未绑定后端或开关关闭
        Ops-->>Caller: 返回 None
    else 已绑定后端且开关均开启
        Ops->>Ops: 校验调用参数
        Ops->>Bus: 触发 telemetry.log / telemetry.mark
        Bus->>Bus: 按 Pattern 筛选 Handler
        opt 有匹配的 Handler
            Bus->>Handler: 传入记录与 next_handler
            Note over Handler: 调用 next_handler(event) 继续处理链
        end
        alt 任一 Handler 短路（未调用 next_handler）
            Handler-->>Bus: 返回 None
            Bus-->>Ops: 返回 None
            Ops-->>Caller: 返回 None
        else 无匹配的 Handler，或所有匹配的 Handler 都继续
            Bus->>Core: 校验最终记录
            opt 校验通过且后端可用
                Core->>Backend: 提交到本地队列
                Backend-->>Core: 返回本地提交结果
            end
            Core-->>Bus: 结束默认处理
            Bus-->>Ops: 返回本地处理结果
            Ops-->>Caller: 返回 None
        end
    end
```

1. `core/events` 定义事件、类型、匹配器和 CORE。内置 Build Handler 通过 `ops.build` 注入 `telemetry` 命名空间。两个 Ops 复用同一个遥测发起入口，先检查当前总线的后端绑定和开关，再校验参数并携带调用上下文触发对应事件。
2. Handler 可以检查、过滤或补充业务属性。调用 `await next_handler(event)` 会继续本次链。返回 `None` 并省略后续调用时，本条记录被短路。在 Handler 内调用遥测 Ops 会开始一条新链，处理原记录时应继续原链。
3. CORE 复核最终数据，并根据宿主策略决定是否提交到遥测记录后端。具体装配方式见第 4 节。EventBus 的调度和扩展包加载契约沿用现状。
4. 遥测入口在触发 Event 前绑定本次调用的来源和关联信息，通过 EventBus 的私有 `trigger_context` 传给 CORE。继续当前事件链时沿用原调用的来源。Handler 主动调用遥测 Ops 时开始一条新链，来源按该次 Ops 调用重新确定。字段和取值见第 4.4 节。

插件可以主动记录自身行为，例如 `report_check_started`。也可以订阅 `team.monitor_event` 中的 `task_submitted_for_review`，收到通知后调用遥测 Ops。业务通知与遥测记录由这次显式调用连接。下面的 `log` 示例记录一次真实的 Team 通知。`mark` 示例假设插件提供报告检查功能，基础检查完成，但可选检查不可用，插件仍返回了可用报告。插件在知道结果后主动上报 `sad`。

```python
await ops.telemetry.log(
    event_name="task_submitted_for_review",
)

await ops.telemetry.mark("report_check", kind="sad", reason="optional_check_unavailable")
```

`log` 适合记录过程中的具体事件，`mark` 适合在本次功能结果确定后调用一次。使用次数、成功率和降级率由后端按 `feature` 和 `kind` 聚合。

## 4. 提交、观测边界与取舍

### 4.1 与现有观测模块的关系

[`extensions/observability`](../../../../../openjiuwen/extensions/observability/setup.py) 是 Team 与单 Agent 共用的观测模块。现有 `ObservabilityRuntime` 管理 `TracerProvider`、Span 处理和导出。遥测记录后端放在同一个模块内，增加独立的 OTel Logs 通道。Logs 有独立的配置，可与 Trace 共用支持 Logs 信号的 Collector。

Claude Code 的公开 OpenTelemetry 配置允许分别指定 Logs 和 Trace 的导出器，也允许共用一个 Collector。本设计沿用按信号配置的方式。 [Claude Code 监控文档](https://code.claude.com/docs/en/monitoring-usage#traces-beta)

### 4.2 装配与提交路径

1. 创建 `ExtensionEventBus` 时，现有 `register_builtins()` 自动注册 `telemetry.log`、`telemetry.mark` 及各自的 CORE，并注册遥测的内置 `ops.build` Handler。总线执行标准 `ops.build` 后，`ops.telemetry.log()` 和 `ops.telemetry.mark()` 可用。
2. 宿主在初始化阶段通过 `attach_telemetry_to_bus(bus)` 将共享观测模块的记录提交接口和开关检查一并绑定到指定总线。两个 CORE 和遥测发起入口共用该总线的绑定。接线可在 `ops.build` 前或后完成，已构建的 Ops 在调用时读取该绑定。共享观测模块管理 Logs 后端的初始化、批量导出和退出时的限时刷新。未绑定的总线按 Logs 关闭处理。
3. CORE 校验最终记录后，映射为结构化 OTel 日志。`log` 带 `event_name`，`mark` 带 `feature`、`kind` 和可选 `reason`。CORE 从私有触发上下文读取来源和关联信息。
4. 提交接口把记录交给本地有界队列，后台批量导出。CORE 等待到本地提交结束，远端网络操作由后端承担。统计系统从 `mark` 日志汇总功能使用量和结果分布。

### 4.3 Logs 开关与导出配置

Logs 由观测总开关 `ObservabilityConfig.enabled` 和子开关 `ObservabilityConfig.telemetry_logs.enabled` 共同控制。子开关默认值为 `False`，省略整个 `telemetry_logs` 配置也视为关闭。`telemetry.log` 和 `telemetry.mark` 共用这两个开关。任一开关关闭时，Logs 后端不初始化。

未绑定后端或任一开关关闭时，`ops.telemetry.log()` 和 `ops.telemetry.mark()` 保持可调用，并在参数校验前直接返回 `None`。此时不触发遥测事件，Handler 和 CORE 均不执行，记录不入队、不导出。平台业务入口复用同一个遥测发起入口。

两个开关均开启时，`log` 和 `mark` 共用 `observability.telemetry_logs.exporter` 指定的导出器，取值 `otlp_grpc`、`otlp_http`、`file` 或 `console`，省略该字段时默认使用 `otlp_grpc`。OTLP 导出地址由 `observability.telemetry_logs.endpoint` 指定，默认是 `http://localhost:4317`；`otlp_http` 通常使用 4318 端口（例如 `http://localhost:4318/v1/logs`），由宿主在 Logs 子配置中显式指定。宿主可在 Logs 子配置中覆盖这两个值。

`console` 面向本地调试：记录经同步处理器立刻以 OTel JSON 形态写入进程标准错误流（stderr）。stderr 是诊断流的既有约定，程序产物通道 stdout 不承载遥测输出；需要静默时重定向 stderr 即可。`console` 不做日常运行配置。

本地文件导出使用 `telemetry_logs.exporter: file`。目录由 `telemetry_logs.logs_dir` 指定，默认是 `./telemetry-logs`。Logs 每天生成一个 `telemetry-YYYY-MM-DD.jsonl`，每行是一条结构化记录。两类记录共用文件，分别按 `event_name` 或 `feature`、`kind` 查询。Logs 文件保留期由 `telemetry_logs.file_retention_days` 控制，默认 7 天。

Logs 文件导出配置示例

```yaml
observability:
  enabled: true
  telemetry_logs:
    enabled: true
    exporter: file
```

上例将两类遥测记录写入 `./telemetry-logs/telemetry-YYYY-MM-DD.jsonl`。相对目录以进程工作目录为基准。

### 4.4 来源与关联字段

两类记录使用同一套来源字段。

| 导出字段 | 取值 |
| --- | --- |
| `source.kind` | 调用 Ops 时有框架绑定的包元数据则为 `package`。通过内部业务入口上报并绑定模块标识时为 `platform`。其余情况为 `unknown` |
| `source.package_id` | 来自发起调用的 `EventHandlerOps.package_metadata.package_id`。仅在 `source.kind=package` 时写入 |
| `source.component` | 由内部业务入口提供稳定模块标识，例如 `agent_teams`。仅在 `source.kind=platform` 时写入 |
| `session.id` | 来自调用会话的 `SessionContext.session_id`。没有会话时省略 |
| Trace ID 和 Span ID | 从触发前的有效活跃 Span 上下文读取，写入 OTel LogRecord 的关联字段。没有有效 Span 上下文时省略 |

`source.*` 和 `session.id` 写入日志属性，文件导出使用相同的属性名。业务属性统一写入 `props.<key>`。`event_name` 和 `feature` 保留调用值。同名事件可以按 `source.package_id` 或 `source.component` 区分。来源和关联信息由遥测入口提供，Handler 对 EventInput 或 `props` 的修改只影响业务字段。

### 4.5 提交规则

- **失败隔离。** `await` 等待匹配的 Handler 链和本地提交步骤。远端网络操作由观测后端处理。队列满或导出失败时使用观测后端诊断渠道记录原因，业务入口不以遥测结果决定任务是否成功。诊断日志使用独立入口，以免再次触发遥测事件。
- **Trace 关联。** 活跃 Span 存在时，记录可以携带可信的 Trace 和 Span 标识。CORE 提交的是独立记录，Timeline 上的 Span Event 仍由业务追踪入口按需记录。
- **数据控制。** 发布前按宿主策略约束属性和来源。默认载荷范围是稳定标识、有限选项和数值，提示词、回复、工具原始参数和凭证由宿主策略排除。插件返回改写后的记录也经过 CORE 校验。
- **取舍。** 保留每次 `mark` 的结果记录，后端可以按结果分类和回溯。只在 CORE 增加 Counter 会丢失单次结果。把 `mark` 合并为任意 `log` 则会将结果字段和校验责任分散给调用方。

## 5. 验收场景

| 场景 | 预期 |
| --- | --- |
| 插件分别主动调用 `log` 和 `mark`，且没有业务 Handler | 分别触发正确 Event，CORE 各提交一条记录 |
| 测试插件分别产生成功、可用的部分结果和无可用结果 | 插件按实际结果上报 `ok`、`sad` 和 `bad`，每次执行只提交一条结果记录 |
| 注册按事件名或功能结果匹配的 Handler | 匹配的记录进入 Handler，补充属性后继续提交。短路时本条不提交 |
| Logs 开启时提交 `sad` 或 `bad` 且缺少原因，或属性超出约束 | 拒绝提交，并返回可定位的输入错误 |
| 两个包上报同一个 `event_name`，其中一个在 `props` 声明 `source.package_id` | 按 `source.package_id` 能查到各包自己的记录，业务属性只写入 `props.source.package_id` |
| 给遥测事件增加 Handler 并继续原链，Handler 同时调用遥测 Ops 上报另一条记录 | 原记录保留发起者身份，新记录使用该 Handler 所属包的身份 |
| 平台入口绑定模块标识，或无包元数据的 Ops 上报 | 前者记录 `platform` 和模块标识，后者记录 `unknown`，两者都省略 `source.package_id` |
| Handler 改写后引入不合法属性 | CORE 校验失败，记录不提交 |
| 两个开关均开启且省略 Logs 的 `exporter` 和 `endpoint` | 两种遥测记录都通过 OTLP gRPC 导出到 `http://localhost:4317` |
| 队列满或导出失败 | 主业务正常完成，后端故障有独立诊断 |
| 分别在有和没有活跃 Span 时提交记录 | 两者都能进入 Logs。前者携带 Trace 关联，后者省略关联字段。功能结果仍可按 `feature`、`kind` 聚合 |
| 总开关关闭，Logs 子开关开启 | Logs 后端不初始化。两个 Ops 在校验和触发事件前返回 `None` |
| 总线完成标准 `ops.build`，宿主未绑定 Logs 后端 | 两个 Event 已注册，两个 Ops 可调用，在校验和触发事件前返回 `None` |
| 两条总线均完成 `ops.build`，仅为其中一条绑定已启用的 Logs 后端 | 已绑定的总线可提交记录，另一条仍按 Logs 关闭处理 |
| 省略 Logs 配置或设置 `telemetry_logs.enabled=False`，分别通过插件 Ops 和平台业务入口尝试上报 | 调用直接返回 `None`。不校验遥测载荷，不触发事件，Handler、CORE 和后端均未执行 |
| Logs 选择 `file` 导出并分别调用 `log` 和 `mark` | 两条记录写入同一份 Logs 文件。省略 `logs_dir` 时写入 `./telemetry-logs`，显式指定时写入指定目录 |

## 6. 实施落点

| 位置 | 内容 |
| --- | --- |
| [Core Events](../../../../../openjiuwen/core/events) | 新增两个内置 Event、Ops 装配和提交接口 |
| [共享观测实现](../../../../../openjiuwen/extensions/observability) | 提供结构化记录后端、配置和按总线绑定的接线入口 |
| [现有 Ops 装配参考](../../../../../openjiuwen/core/events/builtins/handler_ops/prompt_compose.py) | 参考 Ops 触发对应事件以及通过 `ops.build` 注入的方法 |

## 评审记录

### 2026-12-20 PR #4635 检视（alan_cheng）

- 主题：公开契约（事件类型、payload 限制、来源与宿主绑定）与实现核对。
- 结论：三点意见——两点代码缺陷（二次初始化覆盖 Trace 脱敏策略、保留期清理误删同目录无关文件）确认成立并已修复；一点为评审材料补齐（本节即该项的落实）。历史机器人意见中 gate 异常隔离、后续开启 Logs、保留期用例均已落实，`observed_timestamp` 经核实由 OTel 1.45.2 构造器默认填充，不作为问题。
- 接口取舍的确认记录：装配机制采用方案 B（事件随 builtins 自动注册、宿主经 `attach_telemetry_to_bus` 绑定 sink/gate），导出器集合从 `otlp_grpc`+`file` 扩至 `otlp_grpc`/`otlp_http`/`file`/`console`，均经 zhanglongmin 逐项确认后修订（2026-12-12 至 2026-12-20，会话内裁决）；宿主接线（jiuwenswarm 侧）按设计第 6 节由平台另行交付。
- 关联：issue #2163（AgentTeams 扩展性）承载本特性需求；实施证据见 [F_20261212_1818](../../../feature-impl/F_20261212_1818_telemetry-extension-events.md)。
- 遗留：交付确认后状态流转（in-development → shipped 并迁 archive）；宿主接线随 jiuwenswarm 提交节奏跟进。

### 2026-12-22 交付确认（zhanglongmin）

- 载体：agent-core PR #4635 已合入 develop（2026-12-21，含三轮检视修复：gate 异常隔离、二次初始化脱敏保持、清理范围收窄）；alan_cheng 检视通过（approve / lgtm）。
- 状态流转：in-development → shipped，active → archive（本节即该遗留项的落实）。
- 剩余遗留更新：宿主接线已在 jiuwenswarm PR !12932 落地（含 pin bump 与三轮宿主侧检视修复，reviewer 已 approve，合并由该仓节奏决定）；平台业务上报点仍按"逐项接入"待业务需求。
