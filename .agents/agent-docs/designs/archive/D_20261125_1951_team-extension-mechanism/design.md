---
id: D-20261125-1951-team-extension-mechanism
title: Team 扩展机制设计（事件 + Ops + 成员接入）
slug: team-extension-mechanism
status: approved
stage: archive
author: zhanglongmin
created: 2026-10-20
updated: 2026-11-25
archived-date: 2026-11-25
version: 1
domain: core
modules: [agent_teams/extensions]
tags: [team, extension, events, policy, reliability, harness]
related: []
type: D
files: []
legacy_path: .agents/agent-docs/designs/archive/D-20261125-1951-team-extension-mechanism/design.md
legacy_revision: ca2b95f6fc5c02a20d334d804071cdc5bc1d43b9
legacy_blob: d0d45954fb6314d296ed2b838f95c516409c920d
---

# Team 扩展机制设计（事件 + Ops + 成员接入）

> 迁入本仓（2026-11-25）。已落地部分由
> [F_100_team-extension-wiring](../../../feature-impl/F_20261024_team-extension-mechanism_team-extension-wiring.md)
> 实施归档；后续扩展点已拆分至
> [D-20261125-1052-team-reliability-harness-events](../D_20261125_1052_team-reliability-harness-events/design.md)
> 并按现状校准，两个扩展点的实施见 F_20261125_1727 / F_20261125_1927。

## 1. 背景与问题 (Why)

Team 需要支持监控事件订阅、工具执行前后处理和协作规则定制。现有能力分散在内部事件监听、工具执行和 Prompt 装配等位置，外部开发者缺少统一的扩展入口。

现有 Team 已提供内部事件监听、公开 `MonitorEvent` 模型及转换机制、Detector 协议和 Prompt Section 装配；第三方 Harness Provider 已支持进程内注册与 entry point 解析。

现有 Policy 与可靠性组件主要在同步路径中构建，coordination 会逐个等待内部事件监听器。因此接入异步 EventBus 时，需要明确成员异步准备边界，并将扩展监控事件消费与协调流程分离。工具执行前后处理复用 agent harness 的通用 `tool.call` 扩展；Team 补充团队与成员上下文，并将绕过单 Agent 调度的外部成员工具入口接入同一执行机制。

Team 接入统一 ExtensionEventBus：平台定义事件、匹配规则和默认实现，开发者为已有事件注册 Handler；业务入口通过 `trigger()` 执行扩展链。Team 仅定义业务契约，注册、加载及链调度遵循统一框架。

## 2. 目标与非目标

| 扩展点分组 | 范围 | 交付边界 |
|---|---|---|
| 已落地的扩展点 | Team 监控事件、协作 Policy、通用工具扩展接入 | 两个 Team 业务事件、类型化输入输出、匹配规则、CORE 实现、只读 Team Ops 能力及通用 `tool.call` 的 Team 接入 |
| 后续扩展点 | 可靠性检测器、外部 Harness Provider 接入 | 增加两个业务事件及其 Handler 链，复用已有 Detector 和 Harness Provider SPI |

两组扩展点独立验收。已落地的扩展点不发布后续扩展点的占位接口，已有第三方 Harness 成员保持兼容。

本设计不改变 ExtensionEventBus，不增加 Team 专用注册表、调度器或优先级规则。插件安装、发现、加载、启停、版本和进程分发由统一框架负责；Team 不开放内部数据库、消息总线、调度策略和成员运行时对象。

## 3. 术语与上下文

- **扩展事件**：ExtensionEventBus 中的一次业务调用，由 EventType、EventInput 和 EventOutput 定义。
- **Team 监控事件**：复用现有公开事件模型 `MonitorEvent`，作为扩展事件的输入，不直接传入内部 `EventMessage`。
- **CORE Handler**：事件唯一的默认实现，由平台通过 `register_event_type()` 注册。
- **BUILTIN / USER Handler**：平台内置或个人扩展，通过 `next_handler` 控制调用链。
- **EventHandlerOps**：框架按扩展包和 SessionContext 构建的能力入口，Team 的只读查询位于 `ops.team`。

本文新增事件及模型为目标接口，当前实现状态见 §12。

## 4. 方案设计 (What / How)

### 4.1 总体架构

已落地的扩展点提供 `team.monitor_event` 和 `team.build_policy`；后续扩展点提供 `team.build_reliability` 和 `team.create_harness`。四个 Team 事件均采用两级命名，通过同一个 ExtensionEventBus 注册、匹配和调用 Handler。团队工具执行前后处理复用通用 `tool.call`，不增加 Team 专属工具事件。

```mermaid
flowchart LR
    subgraph A["平台注册"]
        direction TB
        A1["注册 Team 事件、匹配器与 CORE"]
        A2["注册 BUILTIN / USER Handler"]
    end

    subgraph B["能力准备"]
        B1["ops.build"] --> B2["添加 ops.team 查询能力"]
    end

    subgraph C["业务执行"]
        C1["Team 业务入口"] --> C2["EventBus 匹配 Handler"]
        C2 --> C3["USER → BUILTIN → CORE"]
        C3 --> C4["返回 EventOutput"]
    end

    A --> C2
    B2 -->|"供 Handler 查询"| C3
```

Team 扩展点及分组如下。

```mermaid
flowchart LR
    team["team"] --> monitor_event["team.monitor_event"]
    team --> policy["team.build_policy"]
    team -.-> reliability["team.build_reliability（后续扩展点）"]
    team -.-> member["team.create_harness（后续扩展点）"]
    member -.-> spi["CORE 复用 openjiuwen.harness_providers SPI"]
```

实线为已落地的扩展点，虚线为后续扩展点。通用 `tool.call` 由 agent harness 模块定义，不列入 Team 自有事件。

各进程的扩展加载与注册由统一框架负责。Team 复用统一框架提供的 EventBus，Handler 的注册与注销由统一框架管理。

### 4.2 数据流与时序

各时序图以各一个 USER、BUILTIN Handler 表示匹配后的责任链；同层多个 Handler 按注册顺序继续执行。`alt` 表示继续调用与短路两个分支，`opt` 表示条件满足时执行。`next_handler.to(CORE)` 可直接进入 CORE，跳过尚未执行的 USER/BUILTIN Handler。

#### Team 公开监控事件

监控事件桥接层的目标实现命名为 `TeamMonitorEventBridge`，位于 `monitor_event_bridge.py`；消费回调类型为 `MonitorEventDispatcher`，默认队列容量常量为 `DEFAULT_MONITOR_EVENT_QUEUE_CAPACITY`。桥接层只负责公开事件转换、排队和转交统一扩展框架，不改变内部事件投递。

Team 完成状态变更后，Team 监控事件桥接层复用现有 `MonitorEvent.from_event_message()` 转换，将公开监控事件放入监控事件队列。独立消费任务再触发扩展事件，协调监听回调不等待 Handler 链。事件可以来自任意成员，监控事件结果不参与原状态操作的决策。当前可复用 TeamMonitor 绑定 Leader TeamAgent 的监听路径，桥接职责不依赖 Leader 角色。该入口不提供额外去重或恰好一次投递保证。

```mermaid
sequenceDiagram
    participant T as Team 业务操作
    participant O as Team 监控事件桥接层
    participant Q as 监控事件队列与消费任务
    participant B as ExtensionEventBus
    participant U as USER Handler
    participant I as BUILTIN Handler
    participant C as CORE Handler
    T->>T: 完成状态变更
    T->>O: 内部事件
    O->>O: 转换为公开 MonitorEvent
    O->>Q: 非阻塞入队 MonitorEvent 与会话标识
    O-->>T: 返回内部事件处理流程
    Q->>B: 出队后 trigger(team.monitor_event, session)
    B->>B: 按注册 Pattern 匹配监控事件类型、团队、所属成员
    B->>U: handler(event, ops, next)
    alt USER 调用 next_handler(event)
        U->>I: next_handler(event)
        alt BUILTIN 调用 next_handler(event)
            I->>C: next_handler(event)
            C->>C: 结束监控事件链，无业务操作
            C-->>I: TeamMonitorEventOutput
        else BUILTIN 短路
            I->>I: 生成监控事件链返回值
        end
        I-->>U: TeamMonitorEventOutput 或 None
    else USER 短路
        U->>U: 生成监控事件链返回值
    end
    U-->>B: TeamMonitorEventOutput 或 None
    B-->>Q: 返回，继续消费下一条
```

Handler 可以短路，也可以通过 `next_handler.to()` 跳过尚未执行的外层处理器。因此监控事件采用责任链语义，不保证所有匹配订阅者都会执行。整个监控事件链失败时，消费任务记录错误并继续下一条，已完成的 Team 操作不回滚。跨进程事件不保证全局有序或恰好一次交付。

每个会话中的团队运行实例维护独立的监控事件队列和消费任务，避免不同团队或会话之间相互阻塞。队列容量为 1024，单个消费任务按入队顺序处理。队列满时丢弃新监控事件并记录丢弃计数，不阻塞协调流程。慢 Handler 可能延迟该队列的后续监控事件，沿用框架现有的超时与取消规则；桥接层不改写 Handler 链。Runtime 激活时创建消费任务，停止或切换会话时停止接收、取消并等待消费任务退出，未处理监控事件计入丢弃数，不跨会话重放。队列以尽力交付方式处理监控事件，不作为可靠审计存储。

#### 复用通用工具扩展

团队工具与普通工具共用 agent harness 定义的 `tool.call`。输入输出、批量调用、Handler 链、Pattern 和调用标识由通用工具模块定义；Team 不注册独立工具事件或工具 CORE，也不另建 before/after 接口。

框架内置成员通过单 Agent 工具执行入口复用通用扩展。Claude MCP、Codex Dynamic Tools、stdio MCP 等外部成员入口可能直接调用 Team 工具，需要接入相同的通用执行入口；已经经过通用入口的调用不再次触发事件。Team 只补充由宿主绑定的团队和调用成员信息，不允许插件通过改写这些信息切换业务身份。

```mermaid
sequenceDiagram
    participant N as 框架内置成员
    participant E as 外部成员 Gateway
    participant G as 通用工具执行入口
    participant B as ExtensionEventBus
    participant T as 真实 Team 工具
    alt 框架内置成员调用
        N->>G: 工具请求与绑定的团队、成员信息
    else 外部成员调用
        E->>G: 适配为通用工具请求，补充团队、成员信息
    end
    G->>B: trigger(tool.call, session)
    B->>B: 按通用契约匹配并执行 Handler 链
    alt Handler 链执行真实工具
        B->>T: 通用 CORE 调用 Team 工具
        T->>T: 按原调用身份校验权限、参数和业务状态
        T-->>B: 真实业务结果
    else Handler 短路
        B->>B: 按通用契约产生替代输出
    end
    B-->>G: 通用工具调用结果
    alt 框架内置成员调用
        G-->>N: 返回内置成员调用结果
    else 外部成员调用
        G-->>E: 返回外部成员调用结果
    end
```

通用 `tool.call` 按批量请求定义时，团队和成员信息必须关联到各自调用项，不能用一个调用项的身份替代整批身份。工具名筛选、批量命中方式和返回结果处理沿用通用模块契约，不在 Team 中增加另一套匹配规则。

真实 Team 工具继续执行既有身份、权限、参数和状态校验，不依赖可被跳过的 BUILTIN Handler。扩展返回的成功结果不能作为任务或成员状态已改变的依据；Team 控制流程仍以实际业务状态为准。

#### Policy 构建

业务入口绑定本次构建目标及其实际生效配置，以构建目标作为 Input 触发 `team.build_policy`。CORE 和 Handler 通过 `ops.team.policy_context()` 读取同一份只读配置快照。CORE 返回默认 Sections，Handler 可以在 `next_handler()` 返回后追加或改写；短路时直接返回替代 Sections。

构建事件在成员会话已绑定、首次模型请求前的 Team 异步准备阶段触发。当前 `TeamPolicyRail.__init__()` 和 `init()` 均为同步路径，改为只保存构建目标和默认构造所需数据，不在其中调用 `trigger()` 或启动嵌套事件循环。框架内置成员在启动前等待 Policy 构建完成，再将其装入模型提示词及上下文跟踪组件；外部成员在启动前的异步装配中等待 Policy，再构造 Harness 启动上下文。Leader 调用 `build_team` 建队时，等待 Policy 构建完成，并通过工具返回内容向 Leader 提供协作规则。

每个已确定的构建目标与配置快照仅在该准备步骤构建一次；第一轮模型调用或外部 Harness 启动必须等待完成。冷恢复或运行时重建时重新准备，普通模型迭代和压缩重投递不重新触发构建事件。构建失败时当前成员准备失败，不使用半成品或静默回退默认 Policy。

```mermaid
sequenceDiagram
    participant T as Team Policy 构建入口
    participant B as ExtensionEventBus
    participant S as ops.team
    participant U as USER Handler
    participant I as BUILTIN Handler
    participant C as CORE Handler
    T->>T: 绑定构建目标与实际配置快照
    T->>B: trigger(team.build_policy, session)，Input 仅含构建目标
    B->>B: 按注册 Pattern 匹配角色、团队、目标成员
    B->>U: handler(event, ops, next)
    alt USER 调用 next_handler(event)
        U->>I: next_handler(event)
        alt BUILTIN 调用 next_handler(event)
            I->>C: next_handler(event)
            C->>S: policy_context()
            S-->>C: 本次构建的只读实际配置
            C->>C: 根据配置构建默认 Sections
            C-->>I: TeamPolicyBuildOutput
        else BUILTIN 短路
            I->>I: 构建替代 Sections
        end
        I->>I: 追加或改写 Sections
        I-->>U: TeamPolicyBuildOutput
        U->>U: 追加或改写 Sections
    else USER 短路
        U->>U: 构建替代 Sections
    end
    U-->>B: TeamPolicyBuildOutput
    B-->>T: 返回最终 Policy
    T->>T: 校验 Section 结构、名称与保留边界
    T->>T: 解除本次构建上下文绑定
```

该事件仅构建并返回 Team 协作 Policy。CORE 提供默认 Sections，外层 Handler 可以追加、改写或短路替换；最终输出由构建入口校验。将 Policy 装入模型上下文属于调用方的后续流程，不在构建事件内执行。扩展不拥有框架安全 Prompt，真实权限仍由工具执行路径落实。

#### 可靠性检测

成员可靠性组件构建时触发 `team.build_reliability`。Input 仅提供团队、成员和角色作为匹配目标，宿主实际可靠性配置通过 `ops.team.reliability_context()` 查询。CORE 返回默认检测器创建函数集合，USER/BUILTIN Handler 可以在返回阶段追加或调整创建函数，也可以短路返回替代集合。Team 校验输出后为当前成员创建独立 Detector，再交给现有 Monitor 消费运行信号。

```mermaid
sequenceDiagram
    participant R as 成员运行时
    participant B as ExtensionEventBus
    participant U as USER Handler
    participant I as BUILTIN Handler
    participant C as CORE Handler
    participant F as 可靠性工厂
    participant M as Reliability Monitor
    participant P as 原有上报与处置机制
    R->>R: 检查可靠性开关，绑定只读配置快照
    R->>B: trigger(team.build_reliability, session)
    B->>B: 按角色、团队、成员匹配 USER/BUILTIN
    B->>U: handler(event, ops, next)
    alt USER 调用 next_handler(event)
        U->>I: next_handler(event)
        alt BUILTIN 调用 next_handler(event)
            I->>C: next_handler(event)
            C->>C: 读取 ops.team.reliability_context()
            C-->>I: 按实际配置构建的默认检测器创建函数集合
        else BUILTIN 短路
            I->>I: 构建替代检测器创建函数集合
        end
        I->>I: 追加或调整检测器创建函数集合
        I-->>U: TeamReliabilityBuildOutput
        U->>U: 追加或调整检测器创建函数集合
    else USER 短路
        U->>U: 构建替代检测器创建函数集合
    end
    U-->>B: TeamReliabilityBuildOutput
    B-->>R: 返回最终检测器创建函数集合
    R->>R: 校验输出类型、创建函数契约及名称唯一性
    R->>F: 为当前成员创建独立 Detector
    F-->>R: Detector 集合
    R->>M: 组装检测器与原有处置机制
    loop 成员运行信号
        R->>M: Signal
        M->>M: 依次调用 Detector.observe(signal)
        opt 返回 Anomaly
            M->>P: 按 RemediationPolicy 上报与处置
        end
    end
```

扩展链在可靠性组件构建或重建时运行，不为每条 Signal 重新触发构建事件。Detector 保持现有同步纯逻辑契约，不直接执行处置。默认检测器可被短路替换；可靠性总开关仍由宿主配置控制。Signal 与 Team 监控事件按各自产生位置分发，不规定二者的全局先后顺序。

宿主未启用可靠性时不触发构建事件。启用时，在成员异步准备阶段等待事件返回，再调用现有同步工厂创建组件；不在同步 `build_reliability_components()` 内直接等待 EventBus。已有可靠性组件随成员热重建复用时不重复创建 Detector；实际重建组件时重新触发事件。

#### Harness Provider 成员接入

成员装配入口触发 `team.create_harness`。CORE 使用现有 `resolve_provider()` 和 `provider.create()` 返回未启动的 Harness；Handler 可以调整允许的创建配置，或短路提供替代 Harness。最终输出仍须满足公共 HarnessProtocol 和 Team 成员能力要求。

```mermaid
sequenceDiagram
    participant T as Team 成员装配入口
    participant B as ExtensionEventBus
    participant U as USER Handler
    participant I as BUILTIN Handler
    participant C as CORE Handler
    participant P as 现有 Provider SPI
    participant R as ExternalHarnessMemberRuntime
    participant H as 最终 HarnessProtocol 实例
    participant S as 成员会话状态
    T->>B: trigger(team.create_harness, session)
    B->>B: 按 Provider、团队、成员匹配 USER/BUILTIN
    B->>U: handler(event, ops, next)
    alt USER 调用 next_handler(event)
        U->>I: next_handler(event)
        alt BUILTIN 调用 next_handler(event)
            I->>C: next_handler(event)
            C->>P: resolve_provider(name)，create(config)
            P-->>C: 未启动的 HarnessProtocol 实例
            C-->>I: TeamHarnessCreateOutput
        else BUILTIN 短路
            I->>I: 创建替代 Harness
        end
        I-->>U: TeamHarnessCreateOutput
    else USER 短路
        U->>U: 创建替代 Harness
    end
    U-->>B: TeamHarnessCreateOutput
    B-->>T: 返回最终 Harness
    T->>T: 校验实例契约、能力及成员身份边界
    T->>R: 组合 Harness 与成员运行上下文
    T->>R: 绑定 Team 工具、Policy 与实际支持的能力
    alt 恢复已有成员
        R->>S: 读取 checkpoint 与 Policy 投递基线
        S-->>R: 成员恢复状态
        R->>H: 以恢复上下文启动会话
    else 新建成员
        R->>H: 以新会话上下文启动
    end
    H-->>R: 启动结果
    R-->>T: 成员运行时就绪或启动失败
```

Provider 解析仍使用现有进程内注册或 entry point。新增事件包装的是成员创建边界，不增加独立的 Team Provider 注册表。短路不经过默认 Provider 创建，但最终实例仍由 Team 管理成员身份、工具接线、启动、恢复和停止。

恢复已有成员时，替代实例必须支持当前 checkpoint 所属 Provider 和所需恢复能力；不兼容时明确失败，不静默新建会话。Handler 如果在调用 `next_handler()` 后丢弃已创建实例，应按该实例的公共协议释放其资源，避免替换或异常产生资源泄漏。

### 4.3 接口与数据模型

平台在已有 EventType 词表中增加以下业务事件。所有 Team 事件均通过 `register_event_type()` 注册事件类型、匹配函数和唯一 CORE Handler；USER/BUILTIN Handler 通过 `register_event_handler()` 注册。两组扩展点使用相同规则，Team 不维护另一套 EventType 或 Handler 接口。

| EventType 常量 | 值 | 输入 | 输出 | CORE 行为 |
|---|---|---|---|---|
| `TEAM_MONITOR_EVENT` | `team.monitor_event` | `TeamMonitorEventInput` | `TeamMonitorEventOutput` | 完成监控事件，无业务副作用 |
| `TEAM_BUILD_POLICY` | `team.build_policy` | `TeamPolicyBuildInput` | `TeamPolicyBuildOutput` | 构建默认 Team 协作 Sections |
| `TEAM_BUILD_RELIABILITY`（后续扩展点） | `team.build_reliability` | `TeamReliabilityBuildInput` | `TeamReliabilityBuildOutput` | 按现有配置返回默认检测器创建函数集合 |
| `TEAM_CREATE_HARNESS`（后续扩展点） | `team.create_harness` | `TeamHarnessCreateInput` | `TeamHarnessCreateOutput` | 通过现有 Provider SPI 创建未启动 Harness |

| 模型 | 主要字段与约束 |
|---|---|
| `TeamMonitorEventInput` | 团队标识、可选监控事件所属成员标识及现有公开事件模型 `MonitorEvent`；成员标识取自 `MonitorEvent.member_name`，不直接传入内部 `EventMessage` |
| `TeamMonitorEventOutput` | 空结果类型；只表示监控事件链完成，不表示全部 Handler 已收到 |
| `TeamPolicyBuildInput` | 团队、目标角色及可选目标成员标识；仅描述本次构建目标，作为匹配依据 |
| `TeamPolicyContext` | 绑定构建目标的只读配置快照：语言及实际生效的 lifecycle、team_mode、dispatch_mode、teammate_mode、bootstrap_mode、hitt_enabled；通过 Ops 查询，不属于 EventInput |
| `TeamPolicyBuildOutput` | `sections: tuple[PromptSection, ...]`，各 Section 有稳定名称；仅包含 Team 协作 Policy |
| `TeamReliabilityBuildInput`（后续扩展点） | 团队、成员、角色；仅作为本次构建目标与 Pattern 匹配字段 |
| `TeamReliabilityContext`（后续扩展点） | 绑定当前成员的只读实际可靠性配置；通过 Ops 查询，不属于 Input，宿主开关不能由 Handler 改写 |
| `TeamReliabilityBuildOutput`（后续扩展点） | 有稳定名称的检测器创建函数元组；Team 调用创建函数为每个成员创建独立 Detector 实例，不共享状态 |
| `TeamHarnessCreateInput`（后续扩展点） | 团队、成员、Provider 名称、`config: JsonObject`（允许扩展处理的创建配置）与所需能力；身份和恢复约束由 Team 原调用绑定 |
| `TeamHarnessCreateOutput`（后续扩展点） | `harness: HarnessProtocol`，未启动且由当前成员独占；校验通过后交给 Team 成员适配器 |

#### 公共模型与返回值规则

各事件的输入输出继承框架的 `EventInput` / `EventOutput`，所需类型通过公共路径导出。业务入口检查最终输出类型及业务格式：监控事件允许 `TeamMonitorEventOutput` 或 `None`；其余事件必须返回各自对应的 Output，返回 `None` 或错误类型均作为扩展调用错误处理。

#### `team.monitor_event`：团队公开监控事件

`team.monitor_event` 是团队公开监控事件的扩展处理入口，不影响团队内部事件投递。监控事件复用现有 `MonitorEvent` 及其转换机制，不直接传入内部 `EventMessage`。`MonitorEvent` 可变，不额外承诺每个 Handler 获取独立副本或不可变对象。修改监控事件对象不会回写任务状态和成员状态。

监控事件 Pattern 支持 `monitor_event_type`、`team_name` 和 `member_name`，多个条件按 AND 匹配。`monitor_event_type` 匹配 `MonitorEvent.event_type`，不表示框架的 EventType；框架事件类型固定为 `team.monitor_event`。`member_name` 取自公开监控事件的 `MonitorEvent.member_name`，表示监控事件所属成员，不表示接收监控事件的成员，也不根据操作发起者、消息发送方或接收方推断补齐。无具体成员标识的监控事件不匹配指定 `member_name` 的 Handler；省略该条件不限制成员，空 Pattern 仍匹配该事件类型的全部合法监控事件。

#### 通用工具扩展的 Team 接入契约

Team 不定义工具调用的 EventInput、EventOutput、输出字段或调用上下文查询接口。工具参数改写、结果前后处理、Mock、错误传播和日志标识均遵循通用 `tool.call` 契约。

Team 接入时提供可信的团队与成员信息，并确保外部 Gateway 将请求和结果适配到通用工具模型。调用标识沿用通用入口已有标识，不再独立生成另一套标识或提供 Team 专属工具上下文查询。对团队或成员的筛选，通过通用模块约定的上下文字段和匹配能力完成；Team 不修改 EventBus 接口或另建 Pattern。

#### `team.build_policy`：构建目标与实际配置

Input 仅描述构建目标。`ops.team.policy_context()` 返回本次 Policy 构建使用的只读配置，保证 Handler 与 CORE 使用一致的配置。插件无需读取或透传完整 Spec。

团队、角色和目标成员用于标识本次构建对象，不允许 Handler 修改。Handler 可以调整返回的 Policy，但不会修改 Team 的运行配置。Output 返回最终的 Policy Sections。

#### `team.build_reliability`：检测器创建函数集合（后续扩展点）

Output 返回有稳定名称的检测器创建函数集合，而非检测器实例。Team 校验集合后，调用每项的 `create(context)` 为当前成员创建独立 Detector，运行信号和异常处置继续走既有可靠性路径。Handler 可以追加、调整或短路替换创建函数集合，不能改变宿主可靠性总开关。

创建函数集合使用 `tuple[TeamDetectorFactoryContribution, ...]`；每项包含 `name: str` 与 `create: Callable[[TeamDetectorContext], Detector]`。这里的 Factory 指检测器创建函数，`create(context)` 每次返回新的检测器实例，不能返回多个成员共享的有状态实例。`name` 使用插件命名空间，集合内不得重复。`TeamDetectorContext` 提供成员身份和当前路径实际支持的 SignalKind 集合，创建函数据此选择并实例化检测器。现有原生成员信号来自 ReliabilityRail，团队消息信号来自 coordination；其他 Harness 只声明实际已接通的信号，不合成或假定具有原生成员的完整信号集。

实际可靠性配置由 Team 绑定到 `TeamReliabilityContext`，CORE 和 Handler 使用 `ops.team.reliability_context()` 读取一致快照；Input 不携带宿主配置。上下文按当前构建范围隔离，结束、异常或取消时恢复外层绑定。

#### `team.create_harness`：未启动成员实例（后续扩展点）

Input 提供 Provider 名称及允许扩展处理的创建配置；Output 返回未启动的 `HarnessProtocol` 实例。返回实例经校验后由 Team 继续装配，并管理启动、恢复和停止。身份和恢复约束仍来自原调用绑定，CORE 从绑定资源取得必要的完整创建配置。

可改写配置由 Team 的 Provider 适配层显式映射到 Input 的 `config` 字段，仅接受该 Provider 已支持的业务创建参数；未映射字段拒绝改写。团队身份、宿主权限、会话、凭证及 checkpoint 不进入该映射。最终实例按现有 HarnessCard 能力和恢复策略校验，兼容后才启动，不增加新的 Provider SPI。

#### Pattern 匹配规则

##### 支持的字段

Pattern 描述 Handler 要处理哪些调用。字段值来自 Team 自动填充的 Input；匹配本身不授予权限，也不修改 Team 配置。

| 事件 | 支持的 Pattern | 规则 |
|---|---|---|
| 监控事件 | `monitor_event_type`、`team_name`、`member_name` | 监控事件类型、团队名称与监控事件所属成员 |
| Policy | `role`、`team_name`、`member_name` | 构建目标的角色、团队及可选成员 |
| 可靠性构建（后续扩展点） | `role`、`team_name`、`member_name` | 构建目标的角色、团队与成员 |
| Harness 创建（后续扩展点） | `provider`、`team_name`、`member_name` | 原调用配置中的 Provider 名称、团队与成员 |

##### 条件组合与缺失值

所有已填写的条件必须同时满足（AND），字段值按精确值比较。

- Pattern 为 `{}`：没有筛选条件，匹配该 EventType 的全部合法调用。
- Pattern 省略某字段：不限制该维度，即使 Input 中该字段没有值也可以匹配。
- Pattern 指定某字段：Input 必须提供相同值；Input 中字段缺失或为 `None` 时不匹配。

例如，同一次 Policy 构建的 Input 为 `team_name="research-team"`、`role="teammate"`，没有具体目标成员：

| Pattern | 是否匹配 | 原因 |
|---|---|---|
| `{}` | 是 | 没有筛选条件 |
| `{"role": "teammate"}` | 是 | 角色相同，成员不受限制 |
| `{"member_name": "researcher"}` | 否 | 指定了成员，但本次没有目标成员 |
| `{"team_name": "other-team"}` | 否 | 团队名称不同 |

如果同时指定 `team_name`、`role` 和 `member_name`，三个值均相同才匹配。这里“Pattern 未设置成员条件”和“Input 没有目标成员”分别描述注册条件与本次调用，含义不同。

##### 非法条件

Pattern 中已填写的值必须是非空字符串；角色和监控事件类型还须属于对应公开枚举。未知字段、非法类型、空值、空字符串或错误 Input 类型均由该事件的 `match_pattern_func` 返回 `False`。`{"member_name": None}` 是非法条件，不等于省略 `member_name`。

Team 事件不支持隐式通配符或正则，空 Pattern 也不能绕过 Input 类型校验。工具调用的匹配条件和批量匹配规则由通用工具模块定义，不属于本表。

##### 执行时机与范围

匹配函数在事件链入口筛选 USER/BUILTIN Handler；CORE 不参与 Pattern 筛选。后续输入改写不重新匹配或重建执行链。上述规则通过 Team 的 `match_pattern_func` 实现，沿用框架现有接口。

**注册与 Handler 示例**

以下以 `team.build_policy` 为例。平台登记事件定义，开发者为指定团队成员追加业务协作规则。

```python
async def append_business_policy(
    event: Event,
    ops: EventHandlerOps,
    next_handler: EventNext,
) -> EventOutput | None:
    """Append business collaboration sections to the default policy."""
    output = await next_handler(event)
    if not isinstance(output, TeamPolicyBuildOutput):
        raise TypeError("team.build_policy requires TeamPolicyBuildOutput")
    return TeamPolicyBuildOutput(
        sections=(*output.sections, *business_policy_sections()),
    )

event_bus.register_event_type(
    event_type=EventType.TEAM_BUILD_POLICY,
    match_pattern_func=match_team_policy,
    core_handler=team_policy_core,
)

event_bus.register_event_handler(
    event_type=EventType.TEAM_BUILD_POLICY,
    handler=append_business_policy,
    match_pattern={
        "team_name": "research-team",
        "member_name": "researcher",
        "role": "teammate",
    },
)
```

`business_policy_sections()` 是插件实现的函数，返回具有稳定名称的 `PromptSection` 集合。示例只处理 `research-team` 中 `researcher` 的 teammate Policy 构建；去掉某个 Pattern 字段即取消对应限制。USER 为默认注册层级，平台内置贡献显式选择 BUILTIN。两组扩展点的 Team 事件均使用统一的 `(event, ops, next_handler)` 签名。

后续扩展点使用同一注册接口：`append_business_detector` 在返回阶段追加检测器创建函数；`provide_business_harness` 为指定团队成员提供自定义 Harness，直接返回实例，不继续执行默认 Provider 创建逻辑。

```python
async def append_business_detector(
    event: Event,
    ops: EventHandlerOps,
    next_handler: EventNext,
) -> EventOutput | None:
    """Append a member-local detector factory to the default output."""
    output = await next_handler(event)
    if not isinstance(output, TeamReliabilityBuildOutput):
        raise TypeError("team.build_reliability requires TeamReliabilityBuildOutput")
    return TeamReliabilityBuildOutput(
        factories=(*output.factories, business_detector_factory),
    )

async def provide_business_harness(
    event: Event,
    ops: EventHandlerOps,
    next_handler: EventNext,
) -> EventOutput | None:
    """Provide an unstarted custom harness for the matched member."""
    create_input = event.event_input
    if not isinstance(create_input, TeamHarnessCreateInput):
        raise TypeError("team.create_harness requires TeamHarnessCreateInput")

    harness = create_business_harness(create_input.config)
    return TeamHarnessCreateOutput(harness=harness)

event_bus.register_event_handler(
    event_type=EventType.TEAM_BUILD_RELIABILITY,
    handler=append_business_detector,
    match_pattern={"role": "teammate"},
)

event_bus.register_event_handler(
    event_type=EventType.TEAM_CREATE_HARNESS,
    handler=provide_business_harness,
    match_pattern={
        "team_name": "research-team",
        "member_name": "researcher",
        "provider": "acme.remote_agent",
    },
)
```

`business_detector_factory` 由插件实现，每次创建当前成员独立的 Detector。`create_business_harness(config)` 同样是插件自行实现的创建函数，不是框架新增接口；它根据允许的创建配置返回一个新的、未启动的 `HarnessProtocol` 实例，不在不同成员之间共享有状态实例。

示例中的 `acme.remote_agent` 是插件自定义 Provider 名称，沿用现有 Provider SPI 登记与配置。该 Handler 仅匹配 `research-team` 中 `researcher` 的创建请求，返回实例的 Provider 身份必须与本次请求一致。它不调用 `next_handler()`，因此后续 Handler 和 CORE 不再创建 Harness。Team 校验返回实例的身份、能力和恢复兼容性后，继续装配团队工具与 Policy，并管理启动、停止和恢复；Handler 不自行启动成员或接管 Team 生命周期。

**Team Ops 能力**

Team 的 `team_ops_build_handler` 放在平台统一目录 `openjiuwen/extensions/ops_build_handlers/`，由平台初始化统一注册为 `ops.build` 的 BUILTIN Handler。该 Handler 先调用 `next_handler(event)`，校验返回值为 `EventHandlerOpsBuildOutput`，再通过 `output.builder` 添加 `team` namespace 和查询方法；不单独注册新的构建事件或 CORE。

两组扩展点由同一个 Team Ops Build Handler 管理完整的 `team` namespace。已落地的扩展点只注册自身方法，后续扩展点在同一个 Handler 中追加可靠性上下文查询，不重复注册 namespace，也不提前发布占位方法。

Team Ops 的下列方法均采用名词命名，直接读取或计算只读视图，不触发新的事件，也不推进当前业务事件链。继续当前链使用 `next_handler(event)`；框架中其他动词方法会触发新的事件链，不能代替 `next_handler(event)`。本设计不额外提供主动触发 Team 构建事件的动词方法。

| 方法 | 用途 |
|---|---|
| `await ops.team.info()` | 查询当前会话内可访问的团队信息 |
| `await ops.team.members()` | 查询成员只读视图 |
| `await ops.team.member(member_name)` | 查询当前会话内指定团队的单个成员，返回成员只读视图 |
| `await ops.team.tasks()` | 查询当前会话内指定团队的任务列表，返回任务只读视图 |
| `await ops.team.task(task_id)` | 查询当前会话内指定团队的单个任务，返回任务只读视图并校验团队归属 |
| `await ops.team.task_dependencies(task_id)` | 查询指定任务直接依赖的任务及依赖解除状态，返回只读依赖关系集合 |
| `await ops.team.messages(...)` | 按条件分页查询当前会话内可访问的团队消息 |
| `await ops.team.message(message_id)` | 查询指定消息，校验其团队归属和可见权限 |
| `await ops.team.policy_context()` | 获取本次 Policy 构建目标对应的只读 `TeamPolicyContext`，供 CORE 和 Handler 读取实际配置 |
| `await ops.team.reliability_context()`（后续扩展点） | 获取当前可靠性构建的只读 `TeamReliabilityContext`，不允许修改宿主开关 |

上表的资源查询均支持可选关键字参数 `team_name: str | None = None`。省略或传入 `None` 时，使用 Team 业务入口为当前事件绑定的团队；开发者无需从 Input 中取出并手动传入名称。显式指定时，查询当前会话内可访问的目标团队，例如：

```python
await ops.team.tasks()
await ops.team.task(task_id)
await ops.team.tasks(team_name="research-team")
await ops.team.message(message_id, team_name="research-team")
```

当前团队由宿主在业务入口绑定，不依据 Handler 改写后的 Input 重新推断。绑定按调用范围隔离，并发调用互不影响，嵌套调用结束后恢复外层绑定，异常或取消时解除绑定。通用工具调用由 Team 接入层提供相同的团队归属信息，不改变通用工具框架接口。批量工具事件无法唯一确定当前团队时，不绑定默认团队，查询需显式指定 `team_name`，不得取首个调用项的团队作为整批默认值。

Session 仍由框架的 SessionContext 自动绑定，不能仅凭 Session 猜测团队。没有当前团队上下文时，即使会话内只有一个团队，也要求显式填写 `team_name`；无有效 Session、团队不可访问或绑定不一致时明确报错，不回退到任意团队。显式指定团队只改变只读查询目标，不改变当前调用身份或后续业务操作的目标。

资源查询按绑定的 `session_id` 与解析后的团队名定位会话内可访问的 Team Runtime，复用其已有访问检查，不按名称跨会话查找。返回现有 Monitor 模型的只读视图，不暴露内部数据库或 TeamAgent。`policy_context()` 和 `reliability_context()` 不接受 `team_name`，只读取本次构建绑定的上下文。

任务查询自动使用框架绑定的 SessionContext，开发者无需传入 `session_id`。`tasks()` 返回当前会话内所选团队的任务列表；`task(task_id)` 查询该范围内的单个任务，并校验其 `team_name` 与解析后的目标团队一致，不得仅凭 `task_id` 返回其他团队的任务。开发者可从任务列表或任务相关监控事件的 `MonitorEvent.task_id` 获取任务标识；会话绑定只确定查询范围，不隐式推断当前任务。

成员单查、任务依赖和消息查询同样自动绑定当前 Session，并校验所选团队的访问范围，不接受跨会话标识作为查询入口。

- `member(member_name)` 返回成员只读视图；成员不存在时返回 `None`，不能仅凭成员名读取其他团队的成员。
- `task_dependencies(task_id)` 返回该任务直接依赖的关系，不隐式递归查询整张任务图。先校验任务归属，再校验返回关系及其依赖任务均属于当前会话内的指定团队；返回项包含 `task_id`、`depends_on_task_id` 和 `resolved`，不暴露数据库行。合法任务没有依赖时返回空集合，任务不存在或归属不符时明确报错。
- `message(message_id)` 返回消息只读视图，消息不存在时返回 `None`。查询到消息后仍须校验团队归属和可见权限，不能凭标识绕过私信限制。`message_id` 可从消息列表或相关 `MonitorEvent.message_id` 获取。

消息列表的筛选参数及 `team_name` 均为可选关键字参数。默认查询当前团队，例如：

```python
await ops.team.messages(
    from_member_name=None,
    to_member_name=None,
    broadcast=None,
    limit=50,
    cursor=None,
)
```

`from_member_name`、`to_member_name` 和 `broadcast` 按 AND 筛选，未填写时不限制该维度；筛选条件不能扩大调用者的可见范围。先按 Session、团队和权限确定可访问集合，再筛选和分页。沿用宿主的消息可见策略，包括已有 `hide_dm` 限制；没有相应私信访问权限时，不返回其他成员私信。不得将仅有团队查询权限视为拥有全部私信读取权限。

`limit` 范围为 1～200，默认 50；按 `timestamp`、`message_id` 降序稳定排序。返回消息只读视图集合及 `next_cursor`，无后续结果时游标为 `None`。游标由服务端生成，关联当前会话、团队和筛选条件，条件不一致或游标非法时明确报错，不要求开发者解析游标。单条消息查询与列表查询采用相同的可见规则。两种查询都不标记消息已读，不推进业务事件链。

`policy_context()` 通过 Ops Builder 注册，由 Team 在构建入口绑定当前目标和实际配置快照；同一链内 CORE 与 Handler 读取一致值。快照不暴露整个 Spec 或运行时可变引用。并发构建相互隔离，嵌套构建结束后恢复外层绑定，返回、异常或取消时解除当前绑定；在非 Policy 构建上下文中查询返回明确错误。Ops 查询不触发新的 Policy 构建事件。

`reliability_context()` 沿用上述构建范围绑定方式；仅在可靠性构建事件内有效，其他上下文查询时报错，不触发新的构建链。

### 4.4 关键流程

平台登记事件后，统一框架注册匹配的 USER/BUILTIN Handler。Team 业务入口只负责构造 Event、传入已有 Session 并调用 `trigger()`；EventBus 完成会话规范化、匹配、分层执行和每个 Handler 的 Ops 构建。

插件可以调用 `next_handler(event)`、跳至尚未执行的内层级，或直接返回输出。Team 接受这些框架语义，不额外按 priority 排序，不增加独立 Registry 或链执行器。

| 情况 | Team 侧行为 |
|---|---|
| 监控事件 Handler 短路 | 后续监控事件链不执行，已完成的状态变更保留 |
| Policy Handler 短路 | 使用格式和保留边界校验通过的替代 Policy |
| 可靠性构建 Handler 短路 | 校验替代检测器创建函数集合并创建成员独立检测器，默认检测器创建函数不自动补回 |
| Harness 创建 Handler 短路 | 校验替代 Harness，由 Team 继续装配和启动；默认 Provider 创建不执行 |
| 后续扩展点构建异常或输出不合法 | 当前成员组件构建失败，明确返回错误；不自动重新触发事件或回退默认创建 |
| 跳至 CORE | 继续对应 Team 事件的默认实现 |
| 业务事件链异常 | 监控事件入口记录并结束；Policy 构建失败则当前构建失败 |
| 监控事件队列已满或停止时有积压 | 丢弃监控事件并计数，不阻塞协调流程，不自动重放 |
| CORE 已执行后外层抛错 | 不自动重跑构建；已经创建的资源按公共生命周期释放 |
| 取消 | 按原有业务入口与框架规则传播 |

一个 Handler 抛错后能否继续执行其他 Handler、链是否支持超时等行为遵循统一框架，Team 不承诺逐 Handler 自动隔离或 after 异常自动恢复原结果。

工具执行的短路、异常、重复继续和输出处理遵循通用 `tool.call` 契约；Team 不额外规定 CORE 输出快照或结果字段改写规则。真实 Team 操作仍走原有业务校验，不因插件输出自报成功而更新状态。

Policy 和 Detector 的业务纯逻辑约束仍保留：Policy 对同一实际配置应输出稳定内容；Detector 独立于处置。后续扩展点创建的 Detector 和 Harness 实例在成员装配完成后由 Team 现有生命周期管理；重建时重新触发构建事件，插件不得在多个成员间共享有状态实例。

后续扩展点的检测器创建函数和 Harness 实例作为当前进程的 EventOutput 运行时引用传递，不写入 Spec 或 checkpoint。各进程的插件加载与注册仍由统一框架完成。Policy 实际配置由 Team 在构建范围内绑定，不通过业务 Input 透传；上下文在返回、异常和取消时解除，嵌套调用结束后恢复外层绑定。

同步 Spec/Rail 构造不执行异步扩展事件。Policy 和可靠性构建由 Team 成员的异步准备步骤统一等待；会话与目标确定后绑定上下文，构建成功才装配并允许模型请求。监控事件消费任务独立于成员模型执行，不在内部监听回调中等待扩展链。

### 4.5 配置与开关

启用的扩展包、Handler 注册与注销、配置和进程传播均由统一框架管理。Team 不增加 `TeamAgentSpec.extensions`、entrypoint 或 priority 参数。

没有匹配的 USER/BUILTIN Handler 时，EventBus 直接进入 CORE，保持 Team 的默认业务行为。可靠性贡献沿用现有 reliability 开关；Harness Provider 沿用现有 `external_cli_agents` 等配置。Ops 查询使用框架传入的 SessionContext，不自行规范化另一份会话上下文。

监控事件队列容量 1024 是 Team 监控事件桥接层默认值，不新增 EventBus 配置接口或 Handler 超时规则。队列丢弃计数用于判断监控事件积压，不能作为业务事务成功或失败的依据。

## 5. 关键决策与权衡 (ADR)

### 5.1 复用统一事件机制

Team 提供事件定义、匹配器、CORE 和 Ops 能力。独立 Team Registrar/Registry/Dispatcher 会与统一框架重复管理注册生命周期和执行顺序，因此不采用。

### 5.2 复用通用工具扩展

团队工具使用 agent harness 的通用 `tool.call` 及其输入输出、责任链和调用标识。Team 仅补充业务上下文并接入外部成员入口。不再定义独立的 Team 工具事件，避免重复触发和两套输出、Pattern 契约分叉。

### 5.3 接受责任链短路，权限保留在真实业务入口

监控事件和 Policy 都遵循统一责任链，不另建广播或强制追加模式。其代价是监控事件可能被截断、默认 Policy 可能被替换。真实状态操作权限由执行入口落实；不能依赖 BUILTIN Handler 必然运行。

### 5.4 保持 Harness 公共 SPI 与两阶段演进

两组扩展点统一使用 EventBus。后续扩展点分别在可靠性组件构建和 Harness 创建边界触发事件；其 CORE 复用现有 Detector 配置与 Provider SPI，不增加平行注册体系。高频 Signal 检测仍由已有 Monitor 同步调用 Detector，避免每条信号重复执行构建链。

## 6. 影响面与兼容性

已落地的扩展点涉及两个 Team EventType、公开监控事件模型、Prompt Section 装配、Team Ops 查询及通用工具入口接入。Team 只定义自身事件的匹配器、CORE 和 Ops 方法；工具扩展模型和匹配规则由 agent harness 模块维护，不调整 EventBus 接口和执行语义，不新增数据库 schema。

Team 专属输入输出、上下文与贡献类型从 `openjiuwen.agent_teams.extensions` 导出；Event、EventInput、EventOutput、EventNext 和 EventType 沿用统一框架的公共导出。框架内置成员复用单 Agent 通用工具入口，外部 Gateway 接入同一入口；不在 Team 工具实例上额外包装并触发一条专属事件链。

现有 Team 辅助模块中的旧名称及工具调用辅助能力需随接入工作对齐，当前实现与目标契约的差异见 §12；仅有这些辅助模块时不表示扩展已生效。

TeamPolicyRail 的同步构造改为保存配置，扩展 Sections 在异步成员准备中安装；`TeamAgentSpec.build()` 和 Rail 的同步初始化接口保持兼容。Team 监控事件新增有界队列与消费任务，不将 EventBus 等待时间串入现有 coordination 的事件监听流程。

后续扩展点追加可靠性构建与 Harness 创建两个事件，在现有工厂和成员装配入口接线；没有匹配扩展时由 CORE 复用既有默认构建逻辑。原 Provider 注册接口及 Detector.observe 契约保持兼容。

`add_event_listener()` 继续用于内部监听，Team 监控事件桥接层复用现有 `MonitorEvent` 转换后触发监控事件扩展。当前可复用 TeamMonitor 绑定 Leader 的监听路径，公开契约不限定桥接入口必须附着于 Leader。

各成员后端调用 Team 工具时均接入通用 `tool.call`，同一次请求不在 Team 层重复触发。不同成员和建队路径均使用 `team.build_policy` 返回的最终协作规则。

个人扩展可修改入参与返回结果；监控事件交付、异常和执行次数遵循统一框架责任链语义，不提供独立订阅者全量执行、after 自动回退或 CORE 恰好一次执行的保证。运行时监控、任务状态和审计应以真实业务状态和执行日志为依据。

## 7. 测试与验证

### 7.1 已落地的扩展点：监控事件、工具与 Policy

#### 公共注册与匹配

验证事件类型与 Pattern 精确匹配、同层注册顺序、进入与返回顺序、短路和 `next.to()`。覆盖各 Team 事件支持的团队、成员、角色或监控事件类型条件同时匹配、单字段省略、空 Pattern 全匹配，以及未知键、错误类型、非法枚举、空字符串都不匹配。

#### Team 监控事件

验证复用现有 `MonitorEvent` 转换与内部事件过滤规则，链失败不回滚已完成的状态变更。覆盖监控事件类型、团队和所属成员的 AND 匹配、单字段省略及空 Pattern；验证成员标识来自 `MonitorEvent.member_name`，不以消息发送方或接收方替代，无成员标识的监控事件不命中指定成员的 Handler。覆盖慢 Handler 不阻塞协调回调、队列满时丢弃计数、消费异常继续下一条，以及停止/会话切换时任务退出与积压清理。

#### 通用工具扩展接入

验证框架内置成员和 Claude MCP、Codex Dynamic Tools、stdio MCP 等外部入口均复用通用 `tool.call`，已经过通用入口的请求不重复触发事件。覆盖单次与批量请求、Team 工具与普通工具混合批次、逐调用项团队和成员身份绑定，以及结果适配。

输入输出、Handler 链和 Pattern 行为沿用通用模块测试；Team 侧验证上下文归属、真实工具的权限和参数校验不被绕过，以及插件返回结果不会直接修改任务或成员状态。日志标识沿用通用调用标识，不再生成独立 Team 标识。

#### Policy 构建与配置

验证默认构建、追加、替换与短路，覆盖角色、leader/framework bootstrap、已有外部成员、恢复和压缩。

Policy 配置验证 Input 仅含构建目标、Ops 返回实际值而非过时 Spec 默认值、CORE 与 Handler 读取同一快照，以及并发/嵌套隔离、异常清理、非构建上下文查询和构建目标改写校验。改写 Input 不得改变 Team 的运行配置。

Policy Pattern 验证团队、角色和目标成员的 AND 匹配；省略 `member_name` 不限制成员，实际目标无成员标识时不能命中指定成员的 Handler。

异步准备验证同步构造不调用 `trigger()`、首次模型调用和已有外部成员启动等待 Policy 完成、构建失败不继续启动、同一准备不重复构建，以及压缩重投递不重跑扩展链。

#### Ops 查询

验证平台统一注册 Team Ops Build Handler、先取得并校验 `EventHandlerOpsBuildOutput` 再扩展 Builder，以及 `team` namespace 和方法不重复注册。已落地的扩展点不暴露后续扩展点的方法；所有 Team 名词查询均不触发新的业务事件。

Ops 验证会话绑定、团队访问范围和只读视图；Ops 查询不得隐式推进业务事件链。Team Ops 不增加工具调用上下文方法，工具调用关联通过通用模块提供的能力完成。

验证省略 `team_name` 或传入 `None` 时使用宿主绑定的团队，显式名称仅选择当前会话内有权限的团队；无团队上下文时必须显式指定，即使会话内只有一个团队也不得自动猜测。覆盖 Handler 改写 Input 不改变默认团队、并发隔离、嵌套恢复和异常清理，以及切换只读查询目标不会改变调用身份或本次构建目标。

任务查询验证列表仅包含当前会话内指定团队的任务、无任务时返回空列表，以及从列表或监控事件取得标识后查询单个任务。覆盖不同会话同名团队的隔离、同一会话不同团队的隔离、单任务查询的团队归属校验，以及无有效会话时明确报错。

新增查询验证单成员不存在和跨团队同名成员的隔离；任务依赖只返回直接依赖、无依赖时返回空集合，以及任务和依赖端点的归属校验。消息查询覆盖单条与列表结果一致、发送方/接收方/广播筛选组合、分页边界、同时间戳排序、非法或跨范围游标，以及不同会话、不同团队、无权读取私信和 `hide_dm` 限制；查询不得标记已读或改变消息状态。

### 7.2 后续扩展点：可靠性与 Harness 创建

#### 公共事件链

两个新增事件均验证 Pattern 匹配、USER/BUILTIN/CORE 顺序、反向返回、短路和 `next.to(CORE)`；无扩展时与原有默认构建一致。

#### 可靠性构建

验证检测器创建函数的追加和替换、非法集合、默认检测器被短路、成员实例隔离及原有 Signal/处置路径。覆盖宿主关闭可靠性时不触发事件、Input 不含宿主配置、Ops 返回只读实际配置，以及已有组件复用不重新创建 Detector。

#### Harness 创建

验证创建配置改写、替代实例、输出契约、异常资源释放、Team 工具和 Policy 接线，以及 checkpoint 不兼容时明确失败、冷恢复重新触发创建事件。

## 8. 可观测性

注册与 Handler 调用日志复用统一框架的扩展包身份、事件类型和会话关联。Team 事件补充团队、成员、构建目标和处理结果；工具日志沿用通用工具调用标识，并附带团队、成员等业务上下文，不另建标识体系。

监控事件链错误、工具扩展错误、输出格式错误和 Policy 构建失败进入既有日志与指标。参数、完整工具内容、提示词和凭证默认不进入日志；扩展日志不得递归触发自身监控事件。

## 9. 风险与回滚

责任链短路可能截断审计监控事件或替换默认 Policy。长耗时构建 Handler 延迟当前构建；长耗时监控事件 Handler 导致队列积压和丢弃，不阻塞协调回调。业务状态以真实执行结果为准，必要权限始终在真实操作入口检查，Handler 超时和取消沿用统一框架规则。

通过统一框架注销或停用相应 Handler 后，后续调用回到剩余链或 CORE。已经执行的业务操作、外部副作用和进入历史的 Policy 不自动撤销。

Team Ops 仅开放只读查询能力；插件运行权限与隔离由统一扩展框架负责。

## 10. 开放问题 (Open Questions)

暂无。

## 11. 评审记录 (Iteration Log)

| 轮次 | 日期 | 版本 | 评审人 | 结论 | 主要修改/讨论 |
|---|---|---|---|---|---|
| — | 2026-10-16 | 1 | — | draft | 初始草案：基于既定 ExtensionEventBus 定义 Team 两阶段扩展，待正式评审 |

## 12. 实现记录与偏差

### 实际实现

当前代码已提供与统一框架解耦的 Team 侧辅助能力：默认 Policy 构建与只读上下文模型、监控事件队列桥接，以及监控事件和 Policy 的匹配函数。四个 Team 事件的 EventBus 注册、Handler 执行及 Team Ops 注入仍待接入；辅助能力不等于完整扩展已生效。

### 与设计的偏差

现有辅助模块仍含旧事件名称说明，以及独立 Team 工具调用上下文、匹配和结果转换能力。目标设计改为四个两级 Team 事件，并复用通用 `tool.call`；相关代码需在后续接入时对齐。本次仅调整设计文档，不修改或移除这些模块。

### 链接

本设计尚未登记实现 PR 或提交。

### 遗留与后续

后续接入统一框架时，对齐事件名称与通用工具契约，并验证外部成员入口覆盖。

## 13. 参考与关联设计

代码基线：`agent-core` 仓库的 `openjiuwen/agent_teams/monitor/models.py`、`agent/team_agent.py`、`rails/team_tool_rail.py`、`reliability/detectors/base.py`、`prompts/sections.py`、`team_context.py`（后五项位于 `openjiuwen/agent_teams/`），以及 `openjiuwen/harness_protocol/hooks.py`、`openjiuwen/harness_providers/factory.py`。

- SDD-0021：第三方 Agent 与工具暴露相关设计。
- SDD-0022：轨迹可观测性框架。
- SDD-0029：Team Session 与 Runtime 集成。
