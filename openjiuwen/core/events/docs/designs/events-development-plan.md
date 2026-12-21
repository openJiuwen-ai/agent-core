# Events 特性开发计划

## 1. 计划范围与维护规则

- **目标：** 用可独立验证的工作项交付 Events 机制及预置能力。
- **模块边界：** Events 只提供通用事件机制，不依赖 JiuwenSwarm、具体业务执行器或插件管理实现。
- **外部范围：** UI 事件名和 payload、AgentServer、插件装卸、WebUI、E2E 环境由 JiuwenSwarm 对端计划维护。
- **公共契约：** 以 [S_01](../specs/S_01_events-contract.md) 为唯一来源。
- **维护日期：** 2026-11-02。

每个未完成工作项开工前，在 `docs/features/` 建立对应 feature 文档，记录实现文件、接口影响、验收命令和实际结果。当前状态和证据只在第 4 节维护。

## 2. 实际开发工作项

### EV-01 公共接口契约可供外部开发

- **目标与范围：** 提供稳定、可导入、可类型检查的公共接口，使 Swarm 可以基于 Protocol 和自有 Fake 并行开发。
- **交付范围：**
  1. EventType、EventInput、EventOutput、HandlerId、OPS_BUILD_EVENT_TYPE。
  2. HandlerLevel、Event、SessionContext、PackageMetadata、MatchPattern。
  3. EventNext、EventHandlerOpsBuilder、EventHandlerOps、ExtensionEventBusProtocol。
  4. 7 个 Events StatusCode、`__all__` 和接口契约测试。
- **不交付：** ExtensionEventBus、Builder/Ops 真实实现、Fake Bus、注册表和执行链。
- **关键签名：**
  - `register_event_type(event_type, match_pattern_func, core_handler)`。
  - `register_event_handler(event_type, handler, match_pattern, handler_level=USER)`。
  - `Builder.build(package_metadata=None, session_context=None)`。
  - Protocol 中没有 state、initialize 或 close。
- **开工硬前置：** 无。
- **错误契约：** scope 为 `EVENTS`，号段为 `200000`～`200999`，7 个码使用 `200001`～`200007`；不新增 Events 异常类。
- **验收标准：**
  1. EV-01-V-01：公共导出与 S_01 一致。
  2. EV-01-V-02：值对象只读，Protocol 参数、默认值和返回类型一致。
  3. EV-01-V-03：消费方自建最小 Fake 可满足 Protocol；Core 不发布 Fake Bus。
  4. EV-01-V-04：7 个 StatusCode 名称合法、数值唯一并解析为 ValidationError。
- **联合交付：** EV-01 完成后，Swarm 可以开始 M-02 的契约、Server、插件和 WebUI 模拟开发；真实运行时验收仍等待 M-01。

### EV-02 EventBus 可注册并执行事件链

- **目标与范围：** 连续完成注册表、匹配快照和 Handler 执行链，对外形成一致的事件调度行为。
- **交付范围：**
  1. 事件、唯一 CORE、USER / BUILTIN Handler 的原子注册和注销。
  2. HandlerId、注册序号、只读 MatchPattern 和 `ops.` 前缀保护。
  3. 同步匹配、USER → BUILTIN → CORE 排序和稳定执行快照。
  4. EventNext、next、to、短路、反向返回、异常和取消传播。
- **不交付：** Builder/Ops、Session 投影、逐 Handler Ops、`ops.build` 调度和完整业务 `trigger()` 集成。
- **开工硬前置：** EV-01 的公共模型、Protocol 和错误码。
- **验收标准：**
  1. EV-02-V-01：三参数事件登记原子完成；重复、非法登记和非唯一 CORE 被拒绝。
  2. EV-02-V-02：USER / BUILTIN Handler 可登记并幂等注销；注销 EventType 时同步级联删除其 USER / BUILTIN Handler、HandlerId 索引和事件定义；普通入口拒绝 CORE；EV-02 注册记录不含 PackageMetadata，EV-04 起改为随注册记录保存。
  3. EV-02-V-03：匹配结果和同层注册顺序正确；无扩展命中时只保留 CORE。
  4. EV-02-V-04：匹配返回 False 只排除当前 Handler；抛错或返回非 bool 时调用失败。
  5. EV-02-V-05：已生成快照不受后续注册或注销影响，新快照反映最新注册表。
  6. EV-02-V-06：完整链按 USER → BUILTIN → CORE 进入并反向返回。
  7. EV-02-V-07：to(BUILTIN)、to(CORE) 和短路只执行约定范围。
  8. EV-02-V-08：跨任务或失效 EventNext 被拒绝。
  9. EV-02-V-09：event_type 变更被拒绝；event_input 可调整但不重新匹配。
- **联合交付：** EV-02 与 EV-03 在 EV-04 汇合，不单独声明 EventBus 运行时可用。

### EV-03 Builder 可构建独立 Ops

- **目标与范围：** 实现独立于 EventBus 执行引擎的能力目录和上下文 Ops。
- **交付范围：** Builder/Ops 公开具体类、namespace/method 登记、动态访问、Ops 构造和上下文隔离；不引入 Ops 失效机制。
- **关键边界：** `Builder.build(package_metadata, session_context)` 保留 package_metadata；Builder 不保存可变的当前包或当前会话。
- **开工硬前置：** EV-01 的 EventHandlerOpsBuilder、EventHandlerOps、PackageMetadata 和 SessionContext 契约。
- **验收标准：**
  1. EV-03-V-01：Builder/Ops 为公开具体类；合法能力可登记，非法名称、重复和同步函数被拒绝。
  2. EV-03-V-02：同一 Builder 顺序以不同 PackageMetadata / SessionContext 构建两个 Ops，随后可并发调用共享能力且上下文相互隔离。
  3. EV-03-V-03：动态调用把当前 Ops 传给能力；未知 namespace/method 被拒绝，业务异常和取消原样传播。
  4. EV-03-V-04：多个 Ops 可共享能力并发调用（2026-10-21 删除冻结契约后，原“freeze 后 add 被拒绝”不再适用）。
- **联合交付：** EV-03 与 EV-02 在 EV-04 汇合，不保存 EventBus 注册表或执行状态。

### EV-04 EventBus 可完成 Build 和业务调用

- **目标与范围：** 将 EV-02 的执行引擎与 EV-03 的 Builder/Ops 组合为完整 EventBus。
- **交付范围：**
  1. Bus 构造时由 bootstrap 按 `event_types → handler_ops → event_handlers` 自动注册 Core 预置内容，只注册不触发事件；本期只预置 `ops.build` 内置事件和 Build CORE。
  2. 宿主显式触发 Build 后 Bus 保存 Builder，以及 Build Handler 变更门禁。
  3. 普通 `trigger()` 的 Builder 可用性门禁：只判断 Bus 是否已保存 Builder。
  4. `register_event_handler()` 仅关键字 `package_metadata`、Session 投影和逐 Handler Ops。
  5. 名词/动词能力和嵌套事件。
- **不交付：** initialize、公开状态机、close、drain 和 Build 锁；不支持并发 Build，由宿主串行触发。
- **包上下文边界：** USER / BUILTIN 的 PackageMetadata 随 Handler 注册记录保存，构建 Ops 时传入；CORE 使用 None。不从 Event 或 Session 推断。
- **开工硬前置：** EV-02 的稳定执行链和 EV-03 的 Builder/Ops。
- **验收标准：**
  1. EV-04-V-01：宿主显式 `trigger(ops.build)`，Build 链只接受第一次成功结果。
  2. EV-04-V-02：异常、取消、非法结果或能力冲突时丢弃部分结果，首次成功前允许重试。
  3. EV-04-V-03：Build 成功后，重复 Build 和 Build Handler 变更被拒绝。
  4. EV-04-V-04：Bus 尚未保存 Builder 时普通业务 trigger 失败；普通 trigger 不执行 Build。
  5. EV-04-V-05：SessionContext、单智能体 Session 和 None 按 S_01 规范化。
  6. EV-04-V-06：每个实际进入的 Handler 只构建一次 Ops；被跳过的 Handler 不构建 Ops。
  7. EV-04-V-07：名词能力直接执行；动词能力触发独立新链且不自动推进原链。
  8. EV-04-V-08：嵌套调用的 Session 传递正确，异常和取消沿等待关系传播。
- **联合交付：** EV-04 验收通过后进入 EV-05；M-01 必须等待故障隔离语义完成。

### EV-05 扩展 Handler 故障隔离与输出校验

- **优先级：** P0；阻止单个扩展 Handler 击穿 AgentLoop，是 M-01 的硬前置。
- **目标与范围：** USER 与 BUILTIN 使用同一套固定 skip 规则。Handler 自身异常、非 awaitable、输入/输出协议违规时跳过当前 Handler；已执行的下游或 CORE 不得因恢复逻辑重放。
- **交付范围：**
  1. EventType 注册增加可选、仅关键字的 `input_validator` 与 `output_validator`；现有三参数注册和未声明 Validator 的事件保持原行为。
  2. 校验顺序：初始输入 → matcher → Handler → EventNext 新输入 → 下游 → Handler/CORE 输出；`ops.build` 通过普通注册参数声明 Validator，无专用容错分支。
  3. 每次 USER / BUILTIN Adapter 调用仅用局部事实记录下游执行次数、最后成功输出与最后失败；不写入 Bus、Session 或持久化状态。
  4. 下游尚未执行：用该 Handler 收到的原始 Event 继续下游一次；最后一次下游成功：复用该结果（含合法 `None`）；最后一次下游失败：传播该失败，不重跑下游。
  5. 对被隔离的 Handler 写一条 Core error 日志（`event_type`、`handler_id`、`handler_level`、可用的 `package_id`、异常信息），不记录业务 payload，不新增诊断对象或前端错误协议。
- **固定失败边界：**
  - USER / BUILTIN 自身故障（异常、非 awaitable、转发输入或输出 Validator 返回 `False`）：进入上述 skip 恢复。
  - CORE、下游 Handler、Validator 自身故障及 `asyncio.CancelledError`：原样传播，不适用 skip。
  - matcher、Ops 构建等框架错误：原样传播。
- **不交付：** Handler 超时、`.catch()`、策略枚举、自动重试、熔断、自动禁用、Worker/进程隔离、副作用回滚。Handler 超时与 `.catch()` 作为二期独立特性评估。
- **开工硬前置：** EV-04 完整调用链；[F_05](../../../../../.agents/agent-docs/feature-impl/F_events_ev05-handler-fault-tolerance.md) 已建档；S_01、概览、架构与本节 EV-05 范围已对齐。
- **验收标准：** 见 F_05 第 8.1 节 EV-05-V-01～V-14（注册兼容、USER/BUILTIN 前置与后置故障、禁止重放、初始/转发输入、Validator/CORE/取消传播、`ops.build` 通用链路、error 日志与回归）。
- **联合交付：** EV-05 验收通过后进入 M-01 EventBus MVP 联合场景验证（仍可用 Fake 业务 CORE）；真实 Agent 业务路径在 EV-06 验收后纳入 M-01/M-02 扩展场景。


### EV-06 Handler 读取所属包信息

- **目标与范围：** 提供 `ops.package.root()` 和 `ops.package.name()`；读取当前 Handler 登记时绑定的包信息，没有包信息时允许返回 `None`。
- **交付范围：** 预置 Build Handler、方法契约、使用示例，以及实际 Bus 构建和 Registry 安装加载验证。
- **前置：** EV-03 Builder/Ops、EV-04 Build 与普通事件调用；扩展加载验证使用已有 Extension Registry 与 Runtime。
- **验收标准与证明方式：** 见 [F_06 第 7.1 节](../../../../../.agents/agent-docs/feature-impl/F_20261030_events_ops-package.md#71-验证设计) EV-06-V-01～V-06。
- **业务接入：** 方法供 Handler 显式调用，本项不增加业务触发入口，也不改变 M-01、M-02 的原验收范围。

### EV-07 业务 EventType 与 AgentRuntime 集成

- **优先级：** P1；在通用 Bus 已可用前提下，把静态 CORE Handler 接到进程内真实 `BaseAgent` 实例，并落地可复制的业务 EventType/Ops 模式。
- **目标与范围：** CORE Handler 执行时经 `SessionContext.session_id` 与 `get_agent_runtime()` 查询当前 Agent，调用**不再触发同名事件**的内部业务方法；Ops 动词能力继续触发完整嵌套链且 `session_id` 不变。方案细节见 [F_07](../../../../../.agents/agent-docs/feature-impl/F_events_ev07-agent-runtime-business-events.md)。
- **交付范围：**
  1. 在 `events/builtins`（或经 bootstrap 登记的等价入口）增加至少一组示例业务 EventType（建议 `tool.call`，可选 `tool.register`）：EventType 登记、CORE Handler、Build 链上的 Ops 动词能力、示例 BUILTIN/USER 扩展点说明。
  2. CORE Handler 统一通过 `get_agent_runtime().get(session_id)` 取得 `BaseAgent`；未绑定或实例已释放时按事件语义失败（明确 StatusCode 或约定返回值，在 F_07 实施时写入 spec/feature，不静默成功）。
  3. 嵌套触发路径与 EV-04 动词能力一致：Handler A 经 `ops.*` 触发事件 B 时，B 走完整 USER → BUILTIN → CORE，且 B 的 CORE 能解析到与 A 相同的 `session_id`。
  4. 文档与测试说明 CORE 不得调用会再次 `trigger` 同名 EventType 的公开路径（防递归）。
- **不交付：** `AgentRuntime` 本身及 DeepAgent bind/unbind（属 `single_agent` / `harness`，可并行）；TeamAgent 全量场景；JiuwenSwarm 插件装卸与 UI 事件；完整业务 EventType 目录。
- **模块边界：** Events 登记 Handler 与 Ops 能力；对 `BaseAgent` 的内部调用由 harness 或业务模块提供稳定 internal API。Events 不依赖 JiuwenSwarm；允许依赖 `openjiuwen.core.single_agent.agent_runtime` 与已公开的 Agent 能力入口。
- **开工硬前置：** EV-04、EV-05；[F_07](../../../../../.agents/agent-docs/feature-impl/F_events_ev07-agent-runtime-business-events.md) 已建档；harness 侧 Session bind/unbind 可用于联调（非 Events 模块验收阻塞项）。
- **验收标准：**
  1. EV-07-V-01：给定已 bind 的 stub `BaseAgent`，示例 EventType 的 CORE Handler 能经 Runtime 调用约定 internal 方法并返回结果。
  2. EV-07-V-02：未 bind 或 unbind 后，CORE 行为符合 F_07 约定（失败语义一致且有单测）。
  3. EV-07-V-03：Ops 嵌套 `trigger` 后，内层 CORE 仍解析到同一 `session_id` 的 Agent（回归 EV-04 嵌套语义，含 EV-05 下扩展 Handler 仍被隔离）。
  4. EV-07-V-04：`register_builtins` / bootstrap 后宿主完成 Build，示例动词 Ops 可触发嵌套链且无同名事件递归（单测或集成测覆盖）。
  5. EV-07-V-05：示例 EventType 的注册、匹配、三层链与 S_01 不变量兼容；新增错误语义如有则同步 S_01 或 F_07 实施记录。
- **联合交付：** EV-07 可与 M-01 并行推进；M-02 真实工具/能力路径建议在 EV-06 通过后纳入联合场景。

### EV-08 宿主按 Handler ID 限定派发（已撤回）

- **历史目标与范围：** 曾拟为 trigger 增加仅关键字 handler_ids；2026-11-03 决定撤回，当前公开接口不包含该参数。
- **负责人及状态：** 见第 4 节；关联 [F_09](../../../../../.agents/agent-docs/feature-impl/F_events_handler-selection.md) 与 [S_01](../specs/S_01_events-contract.md)。
- **必要前置：** 历史方案依赖 EV-04/05；JiuwenSwarm `session.start` 改为宿主注册时绑定包目标，由事件 matcher 派发。
- **验收：** 回退后的 Protocol/Bus 签名与普通匹配回归；跨仓包定向行为由 JiuwenSwarm 验证。
- **边界：** 无业务事件或 Ops，非授权；不改变原 M-01 的 EV-01～05 MVP 里程碑范围。

### EV-12 FS 事件与 `ops.fs` 能力

- **优先级：** P1；为插件提供受控文件访问，复用会话绑定的 Agent 后端。
- **目标与范围：** 实现 `fs.read`、`fs.write`、`fs.list`、`fs.stat`、`fs.exists`、`fs.ancestors` 六个 CORE 事件，并通过 `ops.build` 注入 `ops.fs.*`。路径解析、沙箱、权限和超时由平台统一处理，不接入 `tool.call`。
- **交付范围：**
  1. 六个事件类型、输入/输出 Validator、CORE Handler 与 `ops.fs` 命名空间。
  2. 通过 `AgentRuntime` 解析当前会话的 Agent，使用其 `deep_config.sys_operation` 执行；未绑定时返回 `denied`。
  3. 统一工作目录播种与恢复、重入保护、超时预算和失败结果模型。
- **不交付：** 流式读写、上传下载、`fs.disconnect`、`tool.call` 接入；不修改 `core/sys_operation/`。
- **开工硬前置：** EV-04、EV-05、EV-07；[F_12](../../../../../.agents/agent-docs/feature-impl/F_events_fs-ops-events.md) 已建档。
- **验收标准：** 见 [F_12 第 6 节](../../../../../.agents/agent-docs/feature-impl/F_events_fs-ops-events.md#6-验证) 的 FS 专项与 Events 回归结果。
- **联合交付：** `fs.*` 可作为宿主内置能力独立验收，不改变 M-01 的既有范围；JiuwenSwarm 插件接入由对端计划维护。

### EV-13 MCP 事件与 `ops.mcp` 能力

- **优先级：** P1；为插件提供受控 MCP 访问，复用进程级 `ResourceMgr` 与调用方 Agent 的能力面。
- **目标与范围：** 实现 `mcp.register`、`mcp.connect`、`mcp.call` 三个 CORE 事件，并通过 `ops.build` 注入 `ops.mcp.*`。运行时声明由 `mcp.register` 动态登记；包声明由 `mcp.connect` 首次建连并发布；`mcp.call` 调用已登记服务的工具。
- **交付范围：**
  1. 三个事件类型、输入/输出 Validator、CORE Handler 与 `ops.mcp` 命名空间。
  2. `mcp.json` 解析、进程级声明表，以及安装、reload、uninstall 与声明和连接的一致性。
  3. 通过 `AgentRuntime` 解析调用方 Agent，`ResourceMgr` 由 `mcp.runtime` 惰性解析 `Runner.resource_mgr`；连接与列工具受事件超时预算约束。
- **不交付：** `mcp.disconnect`、资源读取与提示词方法、`tool.call` 接入；不新增 `ResourceMgr`。
- **开工硬前置：** EV-04、EV-05、EV-07；[F_13](../../../../../.agents/agent-docs/feature-impl/F_events_mcp-ops-events.md) 已建档。
- **验收标准：** 见 [F_13 第 6 节](../../../../../.agents/agent-docs/feature-impl/F_events_mcp-ops-events.md#6-验证) 的 MCP 专项与 Events 回归结果。
- **联合交付：** `mcp.*` 与 `fs.*` 同为宿主内置能力；JiuwenSwarm 插件接入由对端计划维护。

### EV-14 store 持久化与卸载清理

- **目标与范围：** 四个 store 事件与 Ops、宿主目录注入、JSON 文件持久化及 Core 卸载清理。
- **方案与契约：** [F_14](../../../../../.agents/agent-docs/feature-impl/F_20261102_events_ops-store.md)、[S_02 store](../specs/S_02_store.md)，
  卸载协作引用 [Extension S_02](../../../extension/docs/specs/S_02_registry-and-bus.md)。
- **硬前置：** EV-04、EV-06 包信息及既有 Extension 发布与管理事件。
- **验收：** F_14 第 4 节数据、文件、失败、事件、Ops、生命周期六组可独立运行，记录真实命令和结果。
- **Windows 回归修复：** 修复路径前缀误判和旁路锁删除；文件专项 78 passed、1 skipped，扩大回归 810 passed、2 skipped。
- **不交付：** state、package 身份调整、应用保存目录与界面接线、真实业务触发点。

### EV-15 State 持久化、版本与构建依赖

- **责任人：** 李志远。
- **目标与范围：** state.get/set、Session/Application 作用域、CAS、文件持久化、
  自动构建依赖、纯后端状态使用及旧代资源回收；不修改 Bus/Ops 公共调用参数，不实现内置业务 Handler。
- **契约与记录：** [State 规约](../specs/S_03_state.md)、
  [F_15 State](../../../../../.agents/agent-docs/feature-impl/F_20261103_events_ops-state.md)。
- **状态：** 已开发；自动收集修订专项 47 passed，修复 store 后扩大回归 810 passed、2 skipped、0 failed。
  嵌套能力无需透传，普通业务使用 state 不建立面板依赖；结果见 F_15 第 5 节。
  已完成组件、公开入口和下游正式装配验证；真实应用展示和部署路由不作为 SDK 组件验收。

### EV-16 `prompt.section` 事件

- **目标与范围：** 为一次最终 system prompt 组合中的单个 section 提供值型输入、文本改写/省略和 pass-through CORE；由 `prompt.compose` CORE 串行触发，不提供同名 Ops。
- **契约与记录：** [`F_17 prompt.section`](../../../../../.agents/agent-docs/feature-impl/F_20261107_events_prompt-section-event.md)。
- **前置：** EV-04/05 EventBus 与 Builder/Ops、EV-07 AgentRuntime 链路；复用 Harness 的 DeepAgent builder 和 ReActAgent 最终模型边界。
- **状态：** 已实现；事件定义、section 子链、PromptMode 兼容和最终 provider request 接入已完成。
- **不交付：** JiuwenSwarm 业务触发入口、prompt cache、ContextEngine 内部触发和独立 `ops.prompt.section`。

### EV-17 `prompt.compose` 事件与 Ops

- **目标与范围：** 在 before-model-call rails 完成后触发一次完整 prompt section 组合；CORE 经显式 SessionContext 查找 DeepAgent，生成 section output 并串行触发 EV-16；提供同名 `ops.prompt.compose` 的显式新链能力。
- **契约与记录：** [`F_18 prompt.compose`](../../../../../.agents/agent-docs/feature-impl/F_20261107_events_prompt-compose-event.md)。
- **前置：** EV-16、EV-07 AgentRuntime；最终 renderer、ContextWindow 和 usage report 复用同一 request-local compose snapshot。
- **状态：** 已实现；事件/输出 Validator、CORE、Ops Build、Agent Loop 最终渲染和定向回归已完成。
- **不交付：** 通过 Handler Ops 反向触发 agent-loop 自身、隐式当前 Agent/ContextVar、跨请求缓存和 JiuwenSwarm 生产业务接线。

## 3. 依赖关系与开发顺序

```mermaid
flowchart LR
    S01["S_01 已确认契约"] --> EV01["EV-01 公共接口契约"]
    EV01 --> EV02["EV-02 注册与执行引擎"]
    EV01 --> EV03["EV-03 Builder/Ops"]
    EV02 --> EV04["EV-04 完整调用链"]
    EV03 --> EV04
    EV04 --> EV05["EV-05 Handler 故障隔离"]
    EV05 --> EV07["EV-07 AgentRuntime\n与业务 EventType"]
    EV07 --> EV12["EV-12 FS 事件\n与 ops.fs 能力"]
    EV07 --> EV13["EV-13 MCP 事件\n与 ops.mcp 能力"]

    EV04 --> EV14["EV-14 store 持久化与清理"]
    EV14 --> EV15["EV-15 State 持久化\n与构建依赖"]
    EV07 --> EV16["EV-16 prompt.section\n事件"]
    EV16 --> EV17["EV-17 prompt.compose\n事件与 Ops"]
    PackageOps["EV-06 包信息"] --> EV14
    Extension["Extension 包管理与发布"] --> EV14

    EV01 --> Contract["M-02-CONTRACT\nUI 事件与 Session 映射"]
    Contract --> Server["M-02-SERVER"]
    Contract --> Plugin["M-02-PLUGIN"]
    Contract --> WebUI["M-02-WEBUI"]
    Contract --> E2E["M-02-E2E 夹具"]

    EV05 -.-> M01{"M-01 EventBus MVP"}
    EV07 -.-> M01
    EV07 -.-> M02
    EV12 -.-> M02
    EV13 -.-> M02
    M01 ==> M02{"M-02 Swarm 联合验收"}
    Server -.-> M02
    Plugin -.-> M02
    WebUI -.-> M02
    E2E -.-> M02
```

### 3.1 Core 开发顺序

1. EV-01 已完成，公共接口已经可以被 Core 和 Swarm 共同引用。
2. EV-02 和 EV-03 只依赖 EV-01，代码边界独立，可以并行开发。
3. EV-02 和 EV-03 全部通过后，执行 EV-04 完整调用链集成。
4. EV-04 只组装已有执行引擎和 Builder/Ops，并补齐跨模块门禁，不重复实现前两项的内部能力。
5. EV-04 完成后执行 EV-05；先同步失败与输入/输出校验契约，再实现 USER / BUILTIN 固定 skip 与禁止重放，然后可启动 M-01（Fake 业务 CORE）与 EV-06 并行。
6. EV-07 依赖 EV-04 嵌套 Ops 与 EV-05 故障边界；`AgentRuntime` bind/unbind 在 harness 落地后做联调，不阻塞 Events 侧单测（可用 stub Agent）。
7. EV-08 依赖 EV-04 和 EV-05，独立提供 Handler ID 限定派发能力。
8. EV-12 依赖 EV-07 的 AgentRuntime 与会话绑定，先完成 FS 事件及 `ops.fs`，再扩展其他能力事件族。
9. EV-13 复用 EV-07 的运行时解析与 `ops.build` 装配，新增 `ResourceMgr` 依赖和包内 `mcp.json` 声明生命周期。
10. EV-16 复用已有 EventBus Handler 链和 DeepAgent builder，只增加单 section 值型事件；EV-17 在 EV-16 之后接入完整 compose CORE、显式 Ops 和 ReActAgent 最终渲染。
11. EV-16/EV-17 的 Core/Harness 验收与 JiuwenSwarm 生产业务入口分离；后者由消费方另行接线和联调。

建议 EV-02、EV-03、EV-04、EV-05、EV-06、EV-07、EV-08、EV-12、EV-13 分别提交 PR；已经完成的 EV-01 不再作为待开发工作重复排期。

### 3.2 M-02 如何并行

EV-01 已完成，Swarm 不需要等待真实 EventBus 即可开展以下工作：

| 工作包 | 可以先做什么 | 等待什么才能真实验收 |
| --- | --- | --- |
| M-02-CONTRACT | 定义 UI 事件字符串、payload、SessionContext 映射、错误到 UI 状态映射 | EV-01 公共接口已具备 |
| M-02-SERVER | 用消费方自有 Fake 完成 AgentServer 注册、显式 trigger(ops.build) 和业务触发适配 | M-01 真实 Bus |
| M-02-PLUGIN | 用自有 Fake 完成 USER Handler 登记/注销；登记时传入已核实的 PackageMetadata | M-01 快照、故障隔离语义和真实调用 |
| M-02-WEBUI | 用 Mock payload 完成上行操作与下行渲染 | M-02-CONTRACT |
| M-02-E2E | 预建环境、插件样例、测试数据和断言 | M-01 与上述真实实现 |

停止路径不依赖 Events close：AgentServer 停止接收请求，等待自己创建的 trigger 任务，再释放插件和 Bus。插件注销只阻止新快照，运行时负责等待其管理的在途使用。

### 3.3 交付节点

- **M-01 EventBus MVP：** EV-01～EV-05 全部通过。使用 Fake 业务 CORE/能力验证 `宿主 trigger(ops.build) → Bus 保存 Builder → 普通事件 → USER/BUILTIN/CORE → 故障扩展 Handler 被隔离且下游不重复 → 嵌套事件 → 返回`。
- **M-02 Swarm 联合验收：** M-01 加 M-02-CONTRACT/SERVER/PLUGIN/WEBUI/E2E。验证真实事件上行、页面下行、插件装卸、在途等待和宿主停止。

M-02 外部开发可以基于 EV-01 和消费方自有 Fake 并行，但 Mock 结果不代表真实 EventBus 已接通。

## 4. 开发计划与进展

| ID / 名称                          | 状态  | 负责人       | 硬前置 | 验收状态 | 进展说明 |
|----------------------------------|-----|-----------| --- | --- | --- |
| EV-01 公共接口契约                     | 完成  | 张瑶        | 无 | EV-01-V-01～04 通过 | 公共模型、Protocol、错误码及导出已实现；`tests/unit_tests/core/events/test_events_contract.py` 8 项通过 |
| EV-02 EventBus 注册与执行引擎           | 完成  | 张瑶        | EV-01 | EV-02-V-01～09 通过 | 注册表、匹配快照、分层执行链和 EventNext 已实现；EV-02 专项、EV-01 契约及 callback wrap 回归共 69 项通过 |
| EV-03 Builder/Ops                | 完成  | 张瑶        | EV-01 | EV-03-V-01～04 通过 | 公开具体类、上下文隔离和动态调用已实现；EV-03 专项 25 项、Events 回归 64 项通过（冻结契约已于 2026-10-21 删除，现专项 21 项） |
| EV-04 完整调用链集成                    | 完成  | 张瑶        | EV-02、EV-03 | EV-04-V-01～08 通过 | builtin 自动注册、外部 Build（只校验结果类型）、状态门禁、Session 规范化、逐 Handler Ops 和 `ExtensionEventBus` 导出已实现；EV-04 集成 5 项、Events 回归 67 项通过；V-02 的异常/取消与 V-06 的跳过不构建、V-08 的异常传播复用 EV-02/EV-03 覆盖，未新增专项用例 |
| EV-05 扩展 Handler 故障隔离            | 已完成 | 张瑶        | EV-04 | EV-05-V-01～14 已覆盖；Events + callback 468 passed | 外部取消 `trigger()` 未单独覆盖；二期超时/`.catch` 不在范围 |
| EV-06 Handler 包信息能力              | 已完成 | 李志远 | EV-03、EV-04；Extension 已有加载流程 | 专项 19 passed；两个仓库相关回归各 573 passed、1 skipped；静态检查与文档示例通过，见 [F_06 第 7 节](../../../../../.agents/agent-docs/feature-impl/F_20261030_events_ops-package.md#7-验证设计记录与结论) | 不新增业务触发入口；既有符号链接测试因环境权限跳过 |
| EV-07 AgentRuntime 与业务 EventType | 已完成 | 张瑶        | EV-04、EV-05；F_07 已建档 | EV-06-V-01～05 未执行 | 方案见 [F_07](../../../../../.agents/agent-docs/feature-impl/F_events_ev07-agent-runtime-business-events.md)；harness `AgentRuntime` bind/unbind 已部分落地，Events builtins 与示例 CORE/Ops 待实现 |
| EV-08 宿主限定派发 | 已撤回 | 刘瑜 | EV-04/05 | 旧版验证仅作历史记录，见 [F_09](../../../../../.agents/agent-docs/feature-impl/F_events_handler-selection.md#6-验收与未决问题) | 当前 Protocol/Bus 无 handler_ids；宿主按包匹配由 JiuwenSwarm 实现和验证 |
| EV-12 FS 事件与 `ops.fs` 能力 | 已完成 | 李雷 | EV-04、EV-05、EV-07 | FS 专项 23 passed；Events 回归 138 passed | 六个 CORE 事件与 `ops.fs` 已实现；方案见 [F_12](../../../../../.agents/agent-docs/feature-impl/F_events_fs-ops-events.md) |
| EV-13 MCP 事件与 `ops.mcp` 能力 | 已完成 | 李雷 | EV-04、EV-05、EV-07 | MCP 专项与 Events 回归见 [F_13 第 6 节](../../../../../.agents/agent-docs/feature-impl/F_events_mcp-ops-events.md#6-验证) | 三个 CORE 事件与 `ops.mcp` 已实现；动态登记、包声明建连与直调工具共用 MCP 资源面 |
| M-01 EventBus MVP                | 待开始 | 张瑶        | EV-01～EV-05 | 联合场景未执行 | 使用真实 Bus 和 Fake 业务能力；真实 Agent 业务可等待 EV-06 |
| EV-14 store 持久化与卸载清理 | 已完成 | 未登记 | EV-04、EV-06、Extension | Windows 修复后 810 passed、2 skipped | 定义、登记与文件回归见 [F_14](../../../../../.agents/agent-docs/feature-impl/F_20261102_events_ops-store.md)；应用装配由消费方维护 |
| EV-15 State 持久化与构建依赖 | 已开发 | 李志远 | EV-04、EV-06、EV-14、Extension | 810 passed、2 skipped、0 failed | [F_15 State](../../../../../.agents/agent-docs/feature-impl/F_20261103_events_ops-state.md)；宿主展示和路由由消费方验收 |
| EV-16 `prompt.section` 事件 | 已完成 | 未登记 | EV-04、EV-05、EV-07 | 定向组合回归 12 passed、2 warnings | [F_17](../../../../../.agents/agent-docs/feature-impl/F_20261107_events_prompt-section-event.md)；单 section 文本改写/省略、顺序和 PromptMode 已覆盖；无独立 Ops |
| EV-17 `prompt.compose` 事件与 Ops | 已完成 | 未登记 | EV-16、EV-07 | 定向组合回归 12 passed、2 warnings | [F_18](../../../../../.agents/agent-docs/feature-impl/F_20261107_events_prompt-compose-event.md)；CORE、显式新链 Ops、最终 renderer 和 usage snapshot 接入已覆盖 |
| M-02 Swarm 联合验收                  | 待开始 | 张瑶、李雷、李志远 | M-01、五个外部工作包 | 联合场景未执行 | 对端实现进度由 Swarm 计划维护 |

工作项逐项记录进度，交付节点单独记录联合验收结果。

## 附录 A. 验证命令基线

每个工作项按实际改动选择并记录以下命令：

```text
make test TESTFLAGS="tests/unit_tests/core/events/"
make type-check
make check
git diff --check
```

接口测试不能替代行为测试，行为单测不能替代 M-02 真实宿主联调。

## 附录 B. 变更记录

| 日期 | 版本  | 变更                                                                                              | 未解决项                                                                                         |
| --- |-----|-------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------|
| 2026-10-19 | 1.0 | 将当前计划统一编排为 EV-01～EV-04；公共接口契约记为 EV-01 并标记完成；其余三个编号分别对应注册与执行引擎、Builder/Ops、完整调用链集成               | 真实 Session 输入、包上下文包装层和容量参数仍待后续 feature 或联调验证                                                 |
| 2026-10-21 | 1.1 | EV-04 完成，记录验收结果；实现记录见 F_04 第 6 节                                                                | M-01 联合场景未执行；`ops.build` Handler 注册期级别/模式不强制                                                 |
| 2026-10-22 | 1.2 | 新增 P0 工作项 EV-05，确定一期 USER Handler 固定 skip、下游结果复用和输出校验边界；M-01 改为依赖 EV-01～EV-05                   | EV-05 尚未建立 feature、同步公共契约或开始实现；二期 `.catch` 尚未设计                                              |
| 2026-10-23 | 1.3 | EV-05 范围对齐 F_05：USER/BUILTIN 统一 skip、input/output Validator、禁止下游重放；同步 S_01、概览、架构与本计划            | 代码与 EV-05-V-01～14 测试尚未执行                                                                     |
| 2026-10-23 | 1.4 | EV-05 实现并验收：Validator、USER/BUILTIN skip 与禁止重放、`ops.build` 通用 Validator                          | 见 F_05 第 8.2 节；M-01 联合场景待执行                                                                  |
| 2026-10-30 | 1.5 | 新增 EV-06 包信息读取能力，按 F_06 补齐契约、登记与加载验证，并完成目标仓迁移复核                                                 | 不改变既有联合验收范围；验证边界见 F_06                                                                       |
| 2026-10-31 | 1.5 | 新增 P1 工作项 EV-07：CORE 经 AgentRuntime 执行业务、示例 EventType/Ops 嵌套模式；与 M-01/M-02 的关系见 §2 EV-07 与 §3.3 | EV-07 代码与 EV-07-V-01～05 待执行；见 [F_07](../../../../../.agents/agent-docs/feature-impl/F_events_ev07-agent-runtime-business-events.md) |

| 2026-11-02 | 1.6 | Core !110 集成当前目标分支，保留 AgentRuntime 与 Team 工作项；限定派发顺延为 EV-08 / F_09，修复本计划中 AgentRuntime feature 的旧文件名引用 | 公开 handler_ids 契约保持；本轮验证和 Server !99 消费证据见 F_09 第 6 节 |
| 2026-11-02 | 1.7 | 新增 EV-12 FS 事件与 `ops.fs` 能力，补齐六事件、会话后端解析、路径与超时边界 | 见 [F_12](../../../../../.agents/agent-docs/feature-impl/F_events_fs-ops-events.md) 第 7 节 |
| 2026-11-02 | 1.8 | 新增 EV-13 MCP 事件与 `ops.mcp` 能力，补齐包内声明、连接发布、调用与清理 | 见 [F_13](../../../../../.agents/agent-docs/feature-impl/F_events_mcp-ops-events.md) 第 7 节 |
| 2026-11-03 | 1.9 | `mcp.register` 并入 `ops.mcp` 事件族，统一模型、服务与 Ops 装配 | 动态登记不随插件 uninstall 自动清理，见 F_13 第 7 节 |
| 2026-11-03 | 2.0 | 撤回 EV-08 的调用级 handler_ids 接口；session.start 定向选择转到 JiuwenSwarm 宿主的注册与匹配阶段 | 当前契约见 S_01；旧版验证保留在 F_09，不用于证明撤回后的行为 |
| 2026-11-03 | 2.1 | 新增 EV-15 State 持久化、版本与构建依赖；构树期间的 state.get 记录面板依赖 | 宿主真实展示和部署路由不作为 SDK 验收，见 [F_15](../../../../../.agents/agent-docs/feature-impl/F_20261103_events_ops-state.md) |
| 2026-11-07 | 2.2 | 新增 EV-16/EV-17：`prompt.section` 单 section 事件、`prompt.compose` 完整组合事件及同名 Ops；接入 rails 后 ReActAgent 最终 system prompt renderer | Core/Harness 定向验证完成；JiuwenSwarm 生产业务触发和跨仓联调仍由消费方维护，见 [F_17](../../../../../.agents/agent-docs/feature-impl/F_20261107_events_prompt-section-event.md)、[F_18](../../../../../.agents/agent-docs/feature-impl/F_20261107_events_prompt-compose-event.md) |
