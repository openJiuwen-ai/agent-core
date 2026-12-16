---
title: Persistent Agent F_17 历史设计输入
type: reference
author: LasVie
author_email: song.haoran@h-partners.com
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_17_session-state-record
---

# Persistent Agent F_17 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 上下文、窗口与会话历史。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_17_session-state-record](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_17_session-state-record.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

## 2. 背景、目标与范围

### 2.1 背景与问题

实现前基线（2026-10-13）：执行入口已经按固定顺序调用会话状态记录接入点：`execution.started` 之后 `load`，原生调用结束、交出候选之后 `save`，再记账 `paused` / `final`（[entries.py](../../../../../../openjiuwen/harness/persistent_agent/execution/entries.py) 的 `_load`、`_finish`）。接入点 `seams.session_state_store` 当时抛“未接入”，正式入口因此拒绝执行（I-04 起返回正式实现，见第 5.2.2 节）；共享契约 `LoadedRecord`、`ExecutionEnding`、`WaitingScene` 与 `SessionStateStore` 协议定义在 [integration.py](../../../../../../openjiuwen/harness/persistent_agent/schema/integration.py)。


| Session state 键 | 内容与类型 | 写入方 |
| --- | --- | --- |
| `context` | `{context_id: ModelContext.save_state()}`；当前窗口在 `default_context_id` 下，含 `messages`（`BaseMessage` 子类实例）、`offload_messages`、`last_context_window_access_at` | ContextEngine `save_contexts`（[context_engine.py](../../../../../../openjiuwen/core/context_engine/context_engine.py)） |
| `__react_agent_interruption__` | `ToolInterruptionState`（pydantic 模型）；其中 `interrupt_requests` 的值为 `InterruptRequest` 或其子类 `AskUserRequest` | 原生中断提交（[handler.py](../../../../../../openjiuwen/core/single_agent/interrupt/handler.py) `commit_interrupt`） |
| `__interrupt_auto_confirm__` | `dict[str, bool]`，“本会话记住”的确认选择 | 原生恢复时写入（同上） |
| `deepagent` | `DeepAgentState.to_session_dict()` 的结果（[state.py](../../../../../../openjiuwen/harness/schema/state.py)） | `DeepAgent.save_state`；运行中的最新值缓存在 Session 对象上 |

核对代码时发现四处会影响保存结果的事实：

- **窗口可能未同步。** 原生在正常结束、中断和中止时会调用 `save_contexts` 写回 Session state，但 DeepAgent 外层的后续处理可能在其后改变内存中的上下文。另外，`save_contexts` 在当前 Session 没有原生上下文时，会把 `{}` 写入 `context`，覆盖已加载的窗口。
- **DeepAgent 状态只在正常结束时写回。** 流式路径在正常结束时才调用 `save_state` 把缓存写回 Session state；停止和异常时不写回，缓存仍挂在 Session 对象上。
- **中断请求的子类字段会丢。** `interrupt_requests` 的字段类型是 `InterruptRequest`，按模型导出时只保留基类字段，`AskUserRequest.questions` 会丢失，恢复后无法区分用户回答和工具授权。
- **工具执行中途结束时真实事实丢失或失真。** 同一批工具的结果要等整批返回后才写入窗口。停止、取消或执行中报错的结果取决于执行路径，并不总是删除整组调用：
  - 取消或错误穿出这批工具时（可并行的工具并行执行，或关闭并行执行），原生收尾 `_handle_context_abort` 调用 `_sanitize_cancelled_turn_messages`，删除不完整的工具调用组（assistant 消息与已有结果一并删除）。外部取消和执行中报错共用这一入口，Persistent 的停止和取消在 core 层都表现为取消。
  - 正在执行的是不可并行的工具时，等待它的位置吸收这次取消，整批照常收尾、不删除调用组：执行中的调用得到原生结果 “[Interrupted] Tool … execution was cancelled by user.”；已经返回、但 `AFTER_TOOL_CALL` 等后续处理还没结束的调用也得到同一结果，它已返回的事实丢失；同批尚未开始的调用由 Persistent 控制 Rail 拒绝派发。
  - 工具已返回、后续处理以中止异常结束时，原生把未经后续处理（含宿主安全 Rail 的替换）的原始结果写入窗口。
  PA-10 在其后保存：第一种拿不到这组调用，后两种保存的内容失真或未经处理，由 D-06 解决。

### 2.2 目标与关键场景


### 2.3 本次范围与非目标

## 4. 总体方案与设计取舍

### 4.1 方案概览

`SessionStateStore` 的实现位于执行入口与存储后端之间：`load` 从后端读出整条记录，先校验再写回新 Session 的 state；PA-10 基线 `save` 在 Execution 结束时同步最新窗口和 DeepAgent 状态，整理窗口后连同结束信息组成一条记录，用一次 `set` 写入。`WindowStore` 负责键的派生和后端读写，把后端异常统一转成运行错误，不理解记录内容。原生执行路径在开关打开时保留中途结束的工具调用组，后续处理已完成的结果按最终结果保留、未完成的只留说明（D-06），PA-10 负责终态补位与保存。

PA-11 增加 `checkpoint(context, checkpoint)`：只在一个完整 ReAct 轮次已结束、Execution 将继续时调用。它同步原生窗口和 DeepAgent 状态后，将未整理的完整窗口与 checkpoint 元数据一次写入同一 Session state 键；成功返回前不得开始下一次模型调用。若该轮触发换窗，由 PA-11 将旧窗归档后提交新活动窗口和 rollover 元数据，这次状态写入同时满足 checkpoint，不额外重复保存。Execution 收尾继续调用原有 `save(context, ending)`，执行结束整理和 ending 语义不变。

```mermaid
flowchart LR
    E["执行 / 恢复入口<br/>entries.py"] -- "load(context)" --> S["SessionStateStore 实现"]
    E -- "save(context, ending)" --> S
    R["Persistent ReAct loop<br/>完整轮次边界"] -- "checkpoint(context, metadata)" --> S
    S -- "保存前同步：save_contexts、<br/>DeepAgent.save_state" --> N["原生 DeepAgent / ReAct"]
    N -- "写回 context、deepagent" --> SS["新的空 Session<br/>(NoopCheckpointer)"]
    S -- "读写白名单字段" --> SS
    S -- "load_state / save_state" --> W["WindowStore"]
    W -- "get / set<br/>pa:{编码 agent}:{编码 session}:state" --> B["BaseKVStore<br/>服务端注入"]
    A["PA-06 窗口组装"] -. "读取 load 写回的窗口" .-> SS
```

实线是调用方向，虚线表示 PA-06 在 `load` 之后读取同一份 Session state。存储基础设施由服务端提供，本模块只定义记录格式、键编码和读写逻辑。

### 4.2 关键决策

以下决策均由开发者于 2026-10-14 确认；D-06 的影响范围于同日确认，见第 3 节 Q-01。

#### D-01 保存前同步真实窗口

- 选择与依据：`save` 先通过构造绑定中的实例弱引用取得 `DeepAgent.react_agent.context_engine`，用 `get_context(session_id=…)` 判断本 Session 是否已有原生上下文。有则调用 `save_contexts(session)`，把内存中的最新窗口写回 Session state；没有（原生尚未创建上下文，例如在第一次模型调用前就被停止）则保留 Session 中已加载或已装配的窗口，不调用 `save_contexts`，避免 `{}` 覆盖有效内容。同步失败时终止保存：不调用后端写入、不保存旧快照、不记结束事件。
- 代价与成立条件：依赖构造绑定在 `save` 时仍持有实例（`save` 在实例关闭前调用）。
- 实现体现：第 5.5、5.6 节；PA-10-V-15、V-16。
- 确认依据：开发者 2026-10-14 决策 1。

#### D-02 带类型标记的中断状态编解码

- 选择与依据：`ToolInterruptionState` 的各层结构逐层显式编码，`interrupt_requests` 中每个请求带稳定的类型标记，保存该类型的全部字段，加载时按标记恢复对应的原生对象。类型白名单为 `InterruptRequest`（标记 `interrupt_request`，权限、确认、安全类 Rail 使用）和 `AskUserRequest`（标记 `ask_user_request`，保留 `questions`）。按精确类型匹配，白名单类的子类也视为未知类型；未知类型或未知标记明确失败，不降级为基类，不根据存储内容动态导入类型。
- 代价与成立条件：新增中断请求类型时须扩充白名单和测试；子代理的中断路径一期不出现，出现即失败。
- 实现体现：第 5.2、5.4 节；PA-10-V-04、V-17。
- 相关候选：直接用 `ToolInterruptionState.model_dump` / `model_validate` 往返（子类字段丢失）。
- 确认依据：开发者 2026-10-14 决策 2。

#### D-03 保存 DeepAgent 状态快照

- 选择与依据：把 DeepAgent 已定义的可序列化快照（Session state 的 `deepagent`，`DeepAgentState.to_session_dict()`）纳入白名单。保存前调用 `DeepAgent.save_state(session)`，把缓存在 Session 对象上的最新状态写回 Session state；没有缓存时保留加载时写回的值。加载时原样写回 `deepagent`，由 DeepAgent 按需读取。task-loop 和子代理继续按 PA-05 门禁拒绝，不因保存状态而开放。
- 代价与成立条件：快照中只有 `plan_mode` 是会话级字段，`iteration`、`task_plan`、`stop_condition_state`、`pending_follow_ups` 按次使用。一期单轮执行时，后三者只在 task-loop 路径中读写，跨 Request 恢复不产生效果；task-loop 只在正常结束时清空 `stop_condition_state`，`pending_follow_ups` 是排队中的追加消息。因此在开发计划 PA-24 增加门禁：开放 task-loop 前须核实这些字段跨 Request 的生命周期。
- 实现体现：第 5.4、5.5 节；PA-10-V-18。
- 相关候选：只保存 `plan_mode`（未采用）；一期不保存（原草稿 D-03，已替代，见第 9 节）。
- 确认依据：开发者 2026-10-14 决策 3。

#### D-04 区分无效记录与存储运行故障

- 选择与依据：采用统一异常体系，按处理边界区分：
  1. 后端 `get` / `set` 抛出的任何异常，在 `WindowStore` 中统一转成 `DEEPAGENT_RUNTIME_ERROR` 并保留原因；即使后端抛出的是校验类异常，也不据此认定记录损坏。
  2. 读取成功后再解析和校验：JSON 损坏、结构不合法、版本不支持、身份不匹配、消息或中断请求无法恢复、窗口与中断状态不一致，使用 `build_error(DEEPAGENT_CONTEXT_PARAM_ERROR, …)`，并记录不含正文的诊断日志。pydantic 的 `ValidationError` 在解析边界转换，不让它冒充框架的同名异常。
  3. 入口的加载路径按异常类型放行框架的 `ValidationError`，其他异常按运行故障处理；保存路径的所有失败仍按运行故障处理。不比较错误码，不把所有 `BaseError` 透传。
  加载失败不调用模型、不退回空窗口、不自动覆盖原记录；保存失败不记结束事件。`load` / `save` 接口不变。
- 代价与成立条件：损坏的记录会让该 Session 之后的 Request 都被拒绝，需要服务端告警并人工处理。
- 实现体现：第 5.3、5.6 节；I-05；PA-10-V-09、V-10。
- 相关候选：包内私有异常类（不能豁免错误码规则）；已分类的 `BaseError` 全部透传（会把后端抛出的校验类异常误判为记录损坏）。
- 确认依据：开发者 2026-10-14 决策 4。

#### D-05 存储键分别编码并导出键前缀函数

- 选择与依据：对 `agent_id` 和 `session_id` 分别做标准百分号编码（`urllib.parse.quote(value, safe="")`，冒号和百分号都转义），再拼成 `pa:{编码 agent_id}:{编码 session_id}:`，状态键为前缀加 `state`。归档键、归档索引键（PA-11、PA-12）和宿主按前缀清理都用同一规则；`openjiuwen.harness.persistent_agent` 导出 `session_key_prefix(agent_id, session_id)` 供宿主直接调用，避免两边各写一套编码。记录中保留原始 ID，身份比较用原值，不做大小写、空白或其他归一化。宿主的命名空间隔离责任不变。
- 代价与成立条件：新增一个公开函数；架构 §7.3 的键表改为编码后的写法。
- 实现体现：第 5.2 节；PA-10-V-19。
- 确认依据：开发者 2026-10-14 决策 5。

#### D-06 由原生执行路径保留中途结束时的真实工具事实


  整批结果成功写入窗口后才清空临时记录；停止、取消或执行中报错时保留调用组和临时记录中的消息。批内吸收取消后的整批收尾（不可并行的工具）与中止清理两条路径都遵循以上规则。工具甲已上传成功、工具乙执行时报错的情况与停止、取消相同，统一处理。这些事实能帮助下一任务避免盲目重做，但不能保证绝不重复执行，也不能证明外部操作成功。PA-10 为仍缺结果的调用补 `stopped_tool_placeholder` 结果，内容统一为“结果未取得，实际效果需核实”，不把报错描述成停止，具体结束原因由结束记录说明；该标记沿用原名，覆盖停止、取消和报错三种情况。不推断工具成功或失败，不重复已有真实结果、原生中断结果或已有补位；正常等待确认的调用不补位；保存和加载修补都覆盖 `stopped`、`cancelled` 或 `error` 三种结局。补位不改变故障处理：加载、保存和关键记账失败仍按原规则报错，不当作普通执行结束。
- 代价与成立条件：需要改 core 的 `react_agent.py` 与 `ability_manager.py`，需要 core 维护者评审；开发者确认以“待评审”标注交付，不作为本次合入前置（第 9 节）。开关打开时报错路径的清理行为也随之改变。后续处理被打断的调用只留说明，下一任务看不到返回内容，须自行核实；说明文字由 core 生成，现为英文（Q-02）。只有让后续处理真正中止的情况才按规则 2、3 处理：回调框架记录 Rail 的普通异常后继续执行其余 Rail，这种情况视为处理完成（第 8.1 节）。
- 实现体现：第 5.5、5.9 节；PA-10-V-07、V-14、V-20、V-23～V-30。
- 相关候选：R-03、R-04、R-05、R-10、R-11、R-12（第 4.3 节）。
- 确认依据：方向为开发者 2026-10-14 决策 6；影响范围为同日确认的选项 A，并调整补位文案与适用结局；后续处理未完成时的保存规则为同日确认的选项 B。

#### D-07 一期不支持消息卸载

- 选择与依据：会写卸载缓冲的是 core 的四个上下文处理器：`ToolResultBudgetProcessor`、`MessageOffloader`、`MessageSummaryOffloader` 和分叉版 `MessageOffloader`（经 `ContextProcessor.offload_messages`；卸载到文件时写入工作空间目录，同样不允许）。它们只能经 `ReActAgentConfig.context_processors` 挂载，而 Rail 在首次调用时才注册，Rail 的 `init` 可以在构造检查之后写入该列表。因此分三层：
  1. 构造时：保留按类型拒绝 `ContextProcessorRail`，并检查装配后的 `context_processors`。
  2. Rail 注册完成后、ReAct 创建上下文前：`PersistentModelCallRail` 增加 `before_invoke` 回调，检查实际的处理器列表，发现上述类型即按 `DEEPAGENT_CONFIG_PARAM_ERROR` 标记致命错误并停止，入口在原生退出后抛出该错误，不保存、不记结束事件。
  3. 保存时：`offload_messages` 不为空则保存失败，按运行异常处理，不丢弃缓冲内容、不覆盖旧记录、不记结束事件。
- 代价与成立条件：按类型名单识别；core 新增会卸载的处理器时须同步名单。`ContextEngineConfig` 本身没有卸载开关。
- 实现体现：第 5.6 节；PA-10-V-12、V-21。
- 确认依据：开发者 2026-10-14 决策 7。

#### D-08 待交接完整答案的生命周期暂缓


#### D-09 窗口整理规则

- 选择与依据：按架构 §7.2 细化：已保存的历史段落原样保留；删除带 `temporary_background` 标记的消息；PA-06 的执行头已是一行，保持原样。结局不是等待确认时，在窗口末尾追加一条 `UserMessage`，`metadata` 带 `WINDOW_PART_KEY=execution_end`（新增取值），内容为一行，写法与执行头一致，含 request_id、execution_id、结局、交出的候选（注明以结束记录为准）和群消息扫描位置。等待确认时，窗口末尾待结果的调用保持不动，结束信息只进记录元信息；确认恢复的 Execution 结束时写自己的结束标记。正常等待确认的未配对调用是合法现场，不判为记录损坏。
- 代价与成立条件：窗口中会出现连续的用户消息（结束标记后紧跟下一次的执行头），PA-06 的执行头与背景已是如此。
- 实现体现：第 5.5 节；PA-10-V-03、V-04。
- 相关候选：结束标记用 `AssistantMessage`（像是模型自己说的话）或 `SystemMessage`（部分模型接口不支持对话中途的系统消息）。
- 确认依据：开发者 2026-10-14“其余窗口整理规则按当前架构细化”。

#### D-10 记录格式：JSON 加版本号

- 选择与依据：记录序列化为 JSON，带 `schema_version=1`。消息按 `role` 还原为对应消息类，中断状态按 D-02 编解码。JSON 不会在反序列化时执行代码；结构、版本与身份校验拒绝非法记录，但结构合法的改动（例如改写消息正文）仍能加载，不能当作防篡改保证——记录不被工具改写依赖宿主对存储的隔离（架构 §7.3）。版本号让以后的格式变化可判断、可迁移。
- 代价与成立条件：core 消息或中断状态的字段变化可能导致旧记录无法还原，由往返测试守住；不兼容时按 D-04 校验拒绝。
- 实现体现：第 5.4 节；PA-10-V-11。
- 相关候选：pickle（存储内容可被利用执行代码，且格式绑定 Python 与 core 内部版本）。
- 确认依据：开发者 2026-10-14 决策 4 中“非法 JSON、版本不支持”的分类。

#### D-11 PA-11 逐轮 checkpoint 与 PA-10 V1 结构协作扩展

- 选择与依据：每个完整 ReAct 轮次完成且 Execution 将继续时，在下一次模型调用前调用 `SessionStateStore.checkpoint(context, checkpoint)`。不按 token、流式片段或未完成工具批次写入。普通 checkpoint 同步最新完整窗口后直接保存，不调用终态整理、不删除临时背景、不压缩执行头、不追加执行结束标记；该记录的 `checkpoint` 有值、`ending` 为空。PA-11 若在该轮换窗，则归档旧窗口后一次提交新 ActiveWindow、窗口指针、扫描游标及 rollover 检查点，代替普通 checkpoint。Execution 结束仍走 `save(context, ending)`，按原规则整理并保存，`checkpoint` 置空、`ending` 有值。
- 记录格式：最终格式保持 `schema_version=1`，包含 `checkpoint` 元数据与顶层 `last_group_message_id`，并将 `ending` 设为可选；一条记录必须恰有 checkpoint 或 ending 之一。`SessionCheckpoint` 输入包含 `request_id`、`execution_id`、完整 ReAct 轮次序号、类型（`react_iteration` 或 `rollover`）及最新扫描游标；落库时游标独立于结束语义保存在记录顶层。轮次序号在同一 Execution 内从 1 开始。终态则由 ending 及其身份字段表达。
- 版本兼容：PA-10/PA-11 尚未启用到真实持久化后端；当前实现只在组件级测试中产生过旧记录格式，没有必须保留的线上记录。因此在首次启用前直接把 `schema_version=1` 定义为最终结构，不实现旧格式的游标映射或双结构解码。不是同时支持两种 V1：新代码只接受最终结构；旧组件格式、未知版本或损坏记录按 D-04 失败关闭，不降级为空状态。启用前若发现旧格式记录，须先显式迁移或清理，不能让新旧代码并发读写同一后端。
- 失败与隔离：checkpoint 的同步、校验、编码或存储失败时停止当前 Execution，不得开始下一次模型调用；BaseKVStore `set` 抛错可能发生在写入落地后，不承诺原记录不变。恢复须重载当前记录并结合 PA-17 / PA-18 执行日志确认工具副作用，不盲目重放。checkpoint 接缝仅由 Persistent Agent 显式调用；个人版默认不启用、不增加写入。
- 影响与验证：PA-11 已在 agent-core 扩展协议、V1 schema、编码 / 解码、逐轮 checkpoint、turn-loop 接入及 rollover 合并；Persistent Agent 测试集和 core single-agent 测试集已通过。完整快照逐轮写入带来 IO、序列化与延迟成本，仍须在 AgentServer 的真实 BaseKVStore 上测量；该协作扩展不改变 PA-10 既有终态保存顺序、负责人或当前进度。
- 确认依据：开发者 2026-10-17 确认完整 ReAct 轮次后保存检查点，并按此扩展 PA-11 方案。

### 4.3 替代方案与排除理由

## 5. 详细设计

### 5.1 模块责任与关键不变量


本次须保持的不变量沿用 [S_03](../../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_03_context-and-windows.md)：I-1 唯一状态、I-3 最新窗口、I-4 保存先行、I-5 私有存储。另外保证：

- 记录只含白名单字段，整条记录一次 `set` 写入；读到的记录必须属于本 Agent、本 Session（原始 ID 精确比较）。schema_version=1 的活动记录保存 checkpoint 且不含 ending；终态记录保存 ending 且不含 checkpoint。
- 加载失败时不写后端；保存在写入前失败（同步、检查、编码）时不调用后端写入，原记录不变；后端写入本身抛错时不能保证记录未改变，后端可能已写入新记录。加载时的修补只作用于内存，不回写。
- 等待确认时窗口末尾待结果的工具调用不被追加、补位或删除。
- 补位幂等：已有真实结果、原生中断结果或已有补位的调用不重复补位。

### 5.2 关键类与函数设计

以下路径和名称为本次的目标设计，实现时如有调整同步本节。

#### 5.2.1 关键类定义与说明

| 类名 / 所属模块 | 变更类型与可见范围 | 职责与边界 | 继承 / 实现 / 组合关系 |
| --- | --- | --- | --- |
| `schema/session_record.py` 的 `SessionStateRecord` | 新增；内部 | 唯一 V1 记录结构与校验；拒绝未启用的旧 V1 结构；消息、中断状态的编解码 | pydantic 模型，`extra="forbid"` |
| `execution/session_state.py` 的 `WindowStore` | 新增；内部 | 派生键，读写整条记录，后端异常转运行错误 | 组合注入的 `BaseKVStore` |
| `execution/session_state.py` 的 `ExecutionStateStore` | 新增；内部 | 实现 `SessionStateStore`：加载写回、逐轮 checkpoint、终态同步 / 整理 / 补位 / 保存 | 实现 [integration.py](../../../../../../openjiuwen/harness/persistent_agent/schema/integration.py) 的协议；组合 `WindowStore` |

##### SessionStateRecord


schema_version=1 的最终记录必须且只能满足以下一种状态：非终态活动记录（`checkpoint != None`、`ending == None`）或终态记录（`checkpoint == None`、`ending != None`）。PA-11 的首次活动窗口标识及 rollover 字段在其功能启用后按 S_03 校验；普通 PA-10 checkpoint 不得自行生成窗口切换元数据。

##### WindowStore

| 关键方法签名 | 职责与调用条件 | 参数与返回值说明 | 异常与副作用 |
| --- | --- | --- | --- |
| `async def load_state(self, agent_id: str, session_id: str) -> str \| bytes \| None` | 读取该 Session 的记录 | 返回原始值；没有记录时返回 `None` | 后端任何异常转为 `DEEPAGENT_RUNTIME_ERROR`，保留原因 |
| `async def save_state(self, agent_id: str, session_id: str, payload: str) -> None` | 一次 `set` 写入整条记录 | `payload` 为已序列化的记录 | 同上；覆盖原记录 |

##### ExecutionStateStore

| 关键方法签名 | 职责与调用条件 | 参数与返回值说明 | 异常与副作用 |
| --- | --- | --- | --- |
| `async def load(self, context: PersistentBuildContext) -> LoadedRecord` | 入口在 `execution.started` 之后调用 | 返回等待现场（结局为等待确认时）与群消息游标；没有记录时返回空 `LoadedRecord` | 写回 Session state；记录无效时抛 `DEEPAGENT_CONTEXT_PARAM_ERROR`，不写 Session state |
| `async def checkpoint(self, context: PersistentBuildContext, checkpoint: SessionCheckpoint) -> None` | Persistent ReAct loop 在完整轮次完成、且 Execution 将继续时调用 | 同步窗口和 DeepAgent 状态，校验轮次完整，将当前窗口与 checkpoint 元数据作为一条 V1 记录写入；不做终态整理 | 任一失败均阻止下一次模型调用；后端 set 抛错时记录可能已改变 |
| `async def save(self, context: PersistentBuildContext, ending: ExecutionEnding) -> None` | 入口在交出候选之后、记账结束事件之前调用 | `ending` 由入口构造 | 同步原生状态后一次写入后端；任何失败抛运行错误：写入前失败不调用写入，后端写入抛错时记录可能已改变 |

#### 5.2.2 关键函数定义与说明

| 函数 / 所属模块 | 完整签名与变更类型 | 职责与调用方 | 输入输出及行为约束 |
| --- | --- | --- | --- |
| `execution/session_state.py` 的 `session_key_prefix` | `def session_key_prefix(agent_id: str, session_id: str) -> str`；新增；公开（经 `openjiuwen.harness.persistent_agent` 导出） | 本模块派生状态键；PA-11、PA-12 派生归档键；宿主按前缀清理 | 返回 `pa:{quote(agent_id, safe="")}:{quote(session_id, safe="")}:`；不同身份组合不会得到相同前缀 |
| `schema/session_record.py` 的中断状态编解码 | `def encode_interruption(state: ToolInterruptionState) -> dict`；`def decode_interruption(data: dict) -> ToolInterruptionState`；新增；内部 | `save` / `load` 调用 | 按 D-02 的类型白名单精确匹配；编码遇到未知类型抛运行错误，解码遇到未知标记抛 `DEEPAGENT_CONTEXT_PARAM_ERROR` |
| `execution/session_state.py` 的 `tidy_window` | `def tidy_window(messages: list[BaseMessage], ending: ExecutionEnding, execution_id: str) -> list[BaseMessage]`；新增 | `save` 调用 | 按 D-09 删除临时背景块、追加结束标记；不修改其他消息 |
| `execution/session_state.py` 的 `patch_stopped_calls` | `def patch_stopped_calls(messages: list[BaseMessage]) -> list[BaseMessage]`；新增 | 结局为 `stopped`、`cancelled` 或 `error` 的 `save`，以及加载这三种结局的记录时调用 | 按调用组判断：本组调用之后连续的工具消息里没有结果的调用，在该组结果之后补占位结果，内容为“结果未取得，实际效果需核实”；幂等；其他组用过的同一调用 ID 不算本组的结果 |
| `execution/session_state.py` 的 `unpaired_tool_calls` | `def unpaired_tool_calls(messages: list) -> list[str]`；新增 | 加载校验、保存检查与补位判断 | 按调用组配对：结果只在本组调用之后连续的工具消息中计入；按窗口顺序返回没有结果的调用；补位与原生中断结果都算结果 |
| `execution/session_state.py` 的 `offloading_processors` | `def offloading_processors(agent) -> list[str]`；新增 | 构造入口与 `PersistentModelCallRail.before_invoke` | 识别 `ReActAgentConfig.context_processors` 中会卸载消息的处理器：配置名是已知卸载处理器之一，或引擎登记的类继承自 `MessageOffloader` 或分叉版 `MessageSummaryOffloader`（以新名称登记的子类也能识别）；按类路径比较，不导入处理器模块，避免重新登记 |
| `execution/seams.py` 的 `session_state_store` | 修改 | 入口取接入点 | 由抛“未接入”改为返回绑定 `context.ports.window_backend` 的 `ExecutionStateStore` |
| `execution/entries.py` 的 `_load` | 修改 | 入口加载记录 | 框架的 `ValidationError` 原样透传，其他异常包成 `DEEPAGENT_RUNTIME_ERROR`；保存路径不变 |
| `execution/model_rail.py` 的 `PersistentModelCallRail.before_invoke` | 新增回调 | Rail 注册完成后、ReAct 创建上下文前 | 按 D-07 检查实际处理器；发现会卸载的类型即标记致命错误并停止 |

窗口所在的 Session state 键 `context` 与 `default_context_id` 目前是 [window_assembly.py](../../../../../../openjiuwen/harness/persistent_agent/execution/window_assembly.py) 的私有常量，本次移到 [integration.py](../../../../../../openjiuwen/harness/persistent_agent/schema/integration.py) 供两处共用，并新增标记取值 `EXECUTION_END = "execution_end"`。

### 5.3 接口定义与消息契约

`SessionStateStore` 在现有 `load` / 终态 `save` 基础上增加 `checkpoint`（[integration.py](../../../../../../openjiuwen/harness/persistent_agent/schema/integration.py)）：

| 入口 / 消息 | 调用方 / 消费者 | 输入与成功结果 | 失败语义 |
| --- | --- | --- | --- |
| `load(context) -> LoadedRecord` | 执行与恢复入口 | 最新记录写回新 Session；无记录时返回空 `LoadedRecord` | 后端异常：运行错误，不开始执行；记录无效：`DEEPAGENT_CONTEXT_PARAM_ERROR` 加诊断日志，入口透传 |
| `checkpoint(context, checkpoint) -> None` | Persistent ReAct loop | 完整轮次的整条状态记录写入后端；成功返回后才允许下一次模型调用 | 任何失败：停止当前执行，不继续调用模型 |
| `save(context, ending) -> None` | 执行与恢复入口 | 同步、整理后的终态记录写入后端 | 任何失败：运行错误，不记结束事件 |
| `session_key_prefix(agent_id, session_id) -> str` | 本模块、PA-11 / PA-12、宿主 | 编码后的键前缀 | 无 |

`LoadedRecord.waiting` 在记录结局为 `awaiting_confirmation` 时取 `WaitingScene(request_id, reply_target)`，其余为 `None`；`last_group_message_id` 始终取 V1 记录顶层游标。

游标保存在 V1 记录顶层，`checkpoint` 与 `ending` 不重复携带它。正常执行中的 checkpoint 表示已提交完整 ReAct 轮次；Execution 结束时仍保存终态记录。

### 5.4 数据模型与事实归属

| 数据 | 语义与隔离范围 | 权威位置 | 创建、更新与释放 |
| --- | --- | --- | --- |
| 会话状态记录 | Session 最新已保存的现场；按 Agent 与 Session 隔离 | 后端键 `session_key_prefix(…) + "state"` | 每个完整 ReAct 轮次提交活动 checkpoint；Execution 结束再提交终态记录；服务端按前缀清理 |
| 窗口 `messages` | 当前窗口；只取 `default_context_id` | 记录的 `messages` | 加载时写回 Session state；执行中由原生和 PA-06 追加；保存时同步、整理后写回记录 |
| 中断状态 | 等待确认的现场，含请求子类字段 | 记录的 `interruption` | 只在结局为等待确认时保存；加载时写回 `__react_agent_interruption__` |
| 确认选择 | “本会话记住”，Session 内有效 | 记录的 `auto_confirm` | 每次保存；加载时写回 `__interrupt_auto_confirm__` |
| DeepAgent 状态 | `DeepAgentState` 的可序列化快照 | 记录的 `deepagent_state` | 每次保存（先同步缓存）；加载时写回 `deepagent` |
| checkpoint | 当前执行最近一次完整 ReAct 轮次的身份、序号和类型；不代表 Execution 已结束 | V1 记录的 `checkpoint` | 完整轮次提交；终态保存时清空 |
| 群消息游标 | 服务端确认已扫描到的位置；与 Execution 是否结束无关 | V1 记录顶层 `last_group_message_id` | 每次 checkpoint 或终态保存更新 |
| 结束信息 | 上次 Execution 的结局和交出的候选（超长答案自 2026-10-14 起不再保存，见 D-08 后续） | 记录的 `ending` | Execution 终态保存；普通 checkpoint 时为空 |

白名单之外的 Session state（例如 `__session_memory__`、`offload_messages`、`last_context_window_access_at`、各 Rail 的私有状态）不保存。消息只认 `user`、`assistant`、`tool`、`system` 四种 `role`。

### 5.5 正常执行流程

```mermaid
flowchart TD
    L0["load(context)"] --> L1["WindowStore.load_state<br/>后端异常 → 运行错误"]
    L1 --> L2{"有记录?"}
    L2 -- 否 --> L3["返回空 LoadedRecord"]
    L2 -- 是 --> L4["解析 JSON、校验结构与版本、<br/>核对身份、还原消息与中断状态、<br/>核对窗口与中断状态一致"]
    L4 -- 不通过 --> LX["DEEPAGENT_CONTEXT_PARAM_ERROR<br/>不含正文的诊断日志"]
    L4 -- 通过 --> L5{"上次结局为 stopped、<br/>cancelled 或 error?"}
    L5 -- 是 --> L6["内存中幂等补位"]
    L5 -- 否 --> L7
    L6 --> L7["写回 Session state：窗口、确认选择、<br/>DeepAgent 状态、等待时的中断状态"]
    L7 --> L8["返回等待现场与群消息游标"]

    S0["save(context, ending)"] --> S1{"本 Session 已有原生上下文?"}
    S1 -- 是 --> S2["save_contexts(session)"]
    S1 -- 否 --> S3["保留 Session 中的窗口"]
    S2 --> S4["DeepAgent.save_state(session)"]
    S3 --> S4
    S4 --> S5["取白名单字段并检查：<br/>只有默认窗口、offload_messages 为空、<br/>中断状态与结局一致"]
    S5 --> S6["删除临时背景块"]
    S6 --> S7{"结局"}
    S7 -- "stopped / cancelled / error" --> S8["补位后追加结束标记"]
    S7 -- awaiting_confirmation --> S9["不追加；编码中断状态"]
    S7 -- 其他 --> S10["追加结束标记"]
    S8 --> S11["组成整条记录，一次 set"]
    S9 --> S11
    S10 --> S11

    C0["完整 ReAct 轮次结束，Execution 将继续"] --> C1["同步原生窗口与 DeepAgent 状态"]
    C1 --> C2["确认工具批次完成、调用结果配对"]
    C2 --> C3["保存未整理的活动窗口和 checkpoint 元数据"]
    C3 --> C4{"单条 set 成功?"}
    C4 -- 是 --> C5["才允许下一次模型调用"]
    C4 -- 否 / 异常 --> C6["停止当前 Execution；恢复时结合日志核对"]
```

1. **加载**：后端读取与解析校验分开处理（D-04）。消息的 `role` 不是字符串、或还原时抛出类型错误，都按无效记录处理。工具结果只能紧跟在本组调用之后，出现在其他位置、属于其他组或重复的结果判为无效。窗口与中断状态的一致性规则：结局为等待确认当且仅当有中断状态；等待确认时，只有最后一组调用可以缺结果，该组的调用与中断状态 `ai_message` 的调用逐个一致，缺结果的调用恰好是 `interrupted_tools` 中的调用，每个中断条目中的调用也与窗口中同 ID 的调用一致，这是合法现场。调用按 ID、类型、名称和参数比较，不只比较 ID：原生恢复执行的是中断条目中调用的副本，必须与窗口中显示的调用相同；`index` 只用于流式拼接，消息格式不保存，不参与比较。保存时不在三者之间互相覆盖，不一致即保存失败，加载时判为无效；结局为 `stopped`、`cancelled` 或 `error` 时，缺结果的调用按 D-06 补位；其他结局出现缺结果的调用判为无效。校验通过后才写回 Session state。
2. **执行中**：PA-06 在加载的窗口末尾追加执行头和临时背景块，原生 ReAct 追加任务输入和工作过程，本次不介入。
3. **逐轮 checkpoint（PA-11 协作扩展）**：
   - 仅在模型回复完整结束、整批工具已完成、调用与结果配对，且本次 Execution 将继续时触发；不对流式 token 或未完成的工具批次写盘。
   - 同步原生窗口和 DeepAgent 状态，校验只有默认窗口且 `offload_messages` 为空；保留临时背景与执行头，不调用 `tidy_window`，不补终态标记。
   - 将窗口、checkpoint 元数据和最新群消息游标写为一条 V1 记录，一次 `set`。该方法成功返回前不得开始下一次模型调用。
   - 写入前失败不调用后端；`set` 抛错可能发生在落盘之后，必须停止当前执行，恢复时结合执行日志核对，不把缺少 checkpoint 当作工具未执行。
4. **终态保存**：
   - 同步原生窗口（D-01）和 DeepAgent 状态（D-03）。
   - 取 `default_context_id` 的 `messages`；存在其他窗口、`offload_messages` 不为空、结局为等待确认却没有中断状态，均按保存失败处理（D-07、5.6 节）。
   - 删除临时背景块，执行头保持原样，结局为 `stopped`、`cancelled` 或 `error` 时补位，按 D-09 处理结束标记。其他结局（不含等待确认）若仍有缺结果的调用，按保存失败处理，因为这样的记录加载时会被判为无效；工具结果不紧跟本组调用、或等待现场与中断状态不符时同样按保存失败处理。
   - 组成 V1 `SessionStateRecord`，写入终态 `ending`、清空 `checkpoint`，把群消息游标放在记录顶层，序列化后一次 `set` 写入。
   - 写入成功后，若加载时带有 `pending_answer` 而本次覆盖了它，记 error 日志（D-08）；后端写入抛错时同样记一条，注明“可能已覆盖”；写入前失败时原记录不变，不记该日志。（2026-10-14 随 `pending_answer` 退出删除，见 D-08 后续。）

结束标记示例：`【执行结束】request_id：R1；execution_id：E1；结局：已完成；交出候选：out_…（以结束记录为准）；群消息已扫描到：M180`。（2026-10-14 起“交出候选”改写交接摘要，例如“最终回答 1 段、文件 reports/q3.md（upload，out_…）”，整批准备失败时追加“未交接原因”，见 [F_18](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_18_output-handoff.md) 第 5.5 节。）

### 5.6 异常、中断与重试处理

- **加载时后端异常**：`WindowStore` 转成运行错误，入口包成 `DEEPAGENT_RUNTIME_ERROR`，不调用模型；已记 `execution.started`，服务端按运行异常核对后续做。
- **加载时记录无效**：抛 `DEEPAGENT_CONTEXT_PARAM_ERROR`，诊断日志含 Session、execution_id 与失败类别，不含记录正文；入口透传，服务端不续做；不退回空窗口，不覆盖原记录。
- **保存前同步失败、保存前检查失败或编码失败**：运行错误，不调用后端写入，原记录不变，不记结束事件；服务端按崩溃续做处理。候选可能已交出，但未被任何落盘的结束记录引用，服务端不投递（[F_18](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_18_output-handoff.md) 第 5.8 节）。
- **后端 `set` 抛错**：运行错误，不记结束事件；不能保证记录未改变——后端可能在写入落地后才报错（例如超时）。下一次加载可能读到本次的新记录，续做以执行日志为准（第 5.7 节）。
- **执行前发现会卸载的处理器**：构造时直接校验拒绝；Rail 注册后发现时标记致命错误，入口在原生退出后抛出 `DEEPAGENT_CONFIG_PARAM_ERROR`，不保存、不记结束事件。
- **中途结束**：模型调用中途停止时，已有内容（含完整的工具调用组）与原生中断回复原样保存。工具执行中途被停止、取消或报错时，原生按 D-06 保留调用组、后续处理完成的结果和处理未完成的说明，PA-10 为仍缺结果的调用补位。补位不改变故障处理：中途结束后保存或关键记账失败，仍按上述规则报错。
- **重复加载**：补位只在内存中进行且幂等；同一记录多次加载得到相同窗口。
- **Rail 改写工具参数**：原生在调用真正执行时才把 `BEFORE_TOOL_CALL` 改写的参数写回调用对象，窗口中的 assistant 消息与 `ai_message` 共用该对象，因此正常执行时保存的窗口显示改写后的参数。确认中断发生在执行之前，改写不会写回，等待现场保存的是模型发出的原调用，三者一致；恢复时原生对中断条目调用的副本重新应用 Rail 并执行改写后的参数，窗口仍显示原参数（第 8.2 节）。

### 5.7 并发与一致性

同一 Session 同一时间只有一个执行者，由服务端保证（架构 §3.4 第 1 条），记录读写不加锁、不做条件写入。逐轮 checkpoint 必须串行且严格按已完成轮次递增；checkpoint 写入与下一次模型调用之间有成功屏障。终态记录保存与结束事件记账分别确认，不构成跨存储事务：保存成功而结束记账失败时，下一次加载得到终态记录，续做按 ending 和执行日志判断。后端 `set` 抛错但新记录已经落地时也按结果未知处理，停止当前执行并在恢复时重新加载、核对日志。

### 5.8 持久化与恢复

正常运行期间，每个完整 ReAct 轮次结束后提交一个活动 checkpoint；换窗提交本身充当该轮 checkpoint。Execution 结束时仍提交整理后的终态记录。进程在两个 checkpoint 之间崩溃时，下一次加载得到最近一次成功 checkpoint；checkpoint 后发生但尚未纳入下一 checkpoint 的工具副作用，须由 PA-17 / PA-18 结合执行日志查证。该设计不恢复模型调用栈或 token 位置，也不允许仅凭窗口快照盲目重放。

### 5.9 原生执行路径的事实保留（D-06 接口方案）


**公开配置与参数**（均为可选新增项，默认值保持现有行为）：

| 位置 | 完整签名 | 说明 |
| --- | --- | --- |
| `ReActAgentConfig`（[react_agent.py](../../../../../../openjiuwen/core/single_agent/agents/react_agent.py)） | `retain_tool_facts_on_abort: bool = Field(default=False, ...)` | 打开后，中途结束时保留已发出的调用组和按下表可以进入窗口的消息。Persistent 在构造时打开（[factory.py](../../../../../../openjiuwen/harness/persistent_agent/factory.py)），个人版不打开 |
| `AbilityManager.execute`（[ability_manager.py](../../../../../../openjiuwen/core/single_agent/ability_manager.py)） | `async def execute(self, ctx: AgentCallbackContext, tool_call: Union[ToolCall, List[ToolCall]], session: Session, parallel_tool_calls: bool = True, tag=None, *, on_tool_result: Optional[Callable[[ToolCall, Optional[ToolMessage]], None]] = None) -> List[Tuple[Any, ToolMessage]]` | 同步回调；只在开关打开时由 ReAct 传入，不打开时不传该参数，包装或替换 `execute` 的调用方不受影响 |

**各阶段回调的内容**：回调收到的每条消息都可以进入窗口，“刚取得结果”只报告说明，不报告内容。

| 阶段 | 判定点 | 回调参数 | 被取消时批内收尾用的消息 | 中止清理时 |
| --- | --- | --- | --- | --- |
| 尝试开始（含重试） | `BEFORE_TOOL_CALL` 完成、调用工具之前 | `None`，丢弃此前尝试的记录 | 原生 “[Interrupted] Tool '<name>' execution was cancelled by user.” | 无结果，PA-10 补位 |
| 工具返回 | 工具返回后、`AFTER_TOOL_CALL` 之前 | 说明 `[Result not included] Tool '<name>' returned, but processing of its result did not finish; the content is not included in the context. Verify the actual effect.` | 该说明 | 该说明 |
| 工具抛错（含 `_build_execution_error` 构造的执行错误） | 抛出后、`ON_TOOL_EXCEPTION` 之前 | 说明 `[Error not included] Tool '<name>' raised an exception, but processing of the error did not finish; the error content is not included in the context. Verify the actual effect.` | 该说明 | 该说明 |
| 后续处理全部完成 | 见下文判定 | 最终工具消息（`resolve_tool_message` 的结果，含 Rail 的替换） | 最终消息 | 最终消息 |
| 确认中断 | `ToolInterruptException` | 不报告 | 原生中断处理 | 等待确认现场 |

**“后续处理全部完成”的判定**：成功路径上，`@rail` 包装正常返回，即 `AFTER_TOOL_CALL` 链没有抛出。错误路径上，抛出的仍是工具自己的那个异常，且本次尝试中没有 Rail 链抛出。`@rail` 包装对错误路径上失败的 `ON_TOOL_EXCEPTION` / `AFTER_TOOL_CALL` 链只记日志、照常抛出原错误，因此开关打开时，每个调用的回调上下文改用内部子类 `_ObservedToolCallContext`，记录链抛出的事件，每次尝试开始时清空。判定不满足时保留说明。回调框架对 Rail 的普通异常记录后继续执行其余 Rail，这类失败不会抛出，不计为中止（第 8.1 节）。

**批内收尾**：开关打开时，`execute` 组装结果的两个位置按上表取消息：被取消的调用（不可并行的工具在等待处吸收取消，整批照常收尾）已返回或已抛错时使用说明，不再写成 “cancelled by user”；后续处理以异常中止（例如 `AbortError` 穿出 `AFTER_TOOL_CALL`）时使用说明，不使用 `inputs.tool_msg` 上未经处理的原始结果，也不使用未处理完的错误。开关关闭时两处行为不变。

**临时记录的生命周期**：ReAct 的 `_tool_fact_journals: Dict[str, Dict[str, ToolMessage]]` 按 Session ID 隔离（个人版的一个实例可能同时服务多个 Session）。每批开始时由 `_open_tool_fact_journal` 建立本批记录；回调收到消息时写入，收到 `None` 时删除该调用的记录。整批结果按现有顺序**全部写入窗口后**才清除；写入中被中断时不清除，交给中止清理。中止清理取出即清除；同一 Session 的下一批开始时覆盖；随实例释放，不持久化。

**中止清理**：开关打开时，`_handle_context_abort` 改用 `_retain_cancelled_turn_messages`，不删除不完整的调用组：保留 assistant 消息及紧跟其后、属于本组的结果，再按调用顺序补入临时记录中有、窗口中没有的消息（最终结果或说明）；仍缺结果的调用留给 PA-10 补位。没有对应调用的孤立结果仍删除，紧跟调用组但不属于本组的结果按孤立结果删除；末尾是用户消息时追加原生中断回复的逻辑不变。

**处理失败时保存什么**：后续处理被停止、取消或中止 → 说明；后续处理完成后写入窗口失败 → 临时记录中的最终结果（含安全 Rail 替换后的内容），由中止清理补入；工具仍在执行 → 不可并行路径为原生 “[Interrupted] …” 结果，可并行路径无结果、由 PA-10 补位。


**兼容与评审**：个人版现有中止清理与中断测试不变；测试与证据见第 7.2 节。需要 core 维护者评审，交付时明确标注“待评审”，不作为本次合入前置。

## 6. 影响面与实施设计

### 6.1 修改点与实施顺序

| 实施项 | 模块 / 文件或符号 | 修改内容与责任 | 必要前置 / 独立验证产物 |
| --- | --- | --- | --- |
| I-01 | `schema/session_record.py` | 记录结构、版本、消息与中断状态编解码、校验 | 无；PA-10-V-10、V-11、V-17 |
| I-02 | [integration.py](../../../../../../openjiuwen/harness/persistent_agent/schema/integration.py)、[window_assembly.py](../../../../../../openjiuwen/harness/persistent_agent/execution/window_assembly.py) | 共用窗口所在的 Session state 键；新增 `EXECUTION_END` | 无；PA-06 既有测试回归 |
| I-03 | `execution/session_state.py` | `session_key_prefix`、`WindowStore`、`ExecutionStateStore`、同步、整理与补位 | I-01、I-02；PA-10-V-01～V-06、V-08、V-12、V-13、V-15、V-16、V-18、V-19、V-22 |
| I-04 | [seams.py](../../../../../../openjiuwen/harness/persistent_agent/execution/seams.py)、包导出 | `session_state_store` 返回实现；导出 `session_key_prefix` | I-03 |
| I-05 | [entries.py](../../../../../../openjiuwen/harness/persistent_agent/execution/entries.py) `_load` | 加载路径的错误映射（D-04） | 无；PA-10-V-09、V-10 |
| I-06 | [model_rail.py](../../../../../../openjiuwen/harness/persistent_agent/execution/model_rail.py)、[spec.py](../../../../../../openjiuwen/harness/persistent_agent/schema/spec.py) | 卸载处理器的构造时与 Rail 注册后检查（D-07） | 无；PA-10-V-21 |
| I-07 | `tests/unit_tests/harness/persistent_agent/` | 记录、整理、补位、错误分类单测；真实 DeepAgent 与 `InMemoryKVStore` 的组件测试 | I-01～I-06 |
| I-08 | core `react_agent.py`、`ability_manager.py` 及其测试；Persistent 构造时打开开关 | D-06 原生事实保留 | core 维护者评审标为待完成，不作为本次合入前置；独立验证：PA-10-V-07、V-14、V-20、V-23、V-24、V-26～V-30 |
| I-09（PA-11 协作扩展） | `schema/integration.py`、`schema/session_record.py`、`execution/session_state.py` | 增加 `SessionCheckpoint` / `SessionStateStore.checkpoint`，扩展唯一 V1 记录结构、不增加旧结构映射；保留既有终态 `save` 整理顺序，并在终态记录中清空 checkpoint | PA-11 先完成接口与记录扩展；PA-10-V-33～V-37；不修改个人版默认路径 |

I-01～I-07 与 I-08 分别提交；I-08 交付时标注需要 core 维护者评审，不作为本次合入前置。I-09 的 PA-11 协作扩展已在 agent-core 完成组件实现与测试，不改变 I-01～I-08 的历史验收结果。PA-10 V1 与 PA-11 扩展尚未启用到真实 AgentServer 持久化后端；按开发者确认，无需保留历史线上记录。因此 V1 直接采用最终结构，不实现旧结构兼容；首次接入真实后端前仍须检查并处理可能存在的旧结构记录，不能静默解释。

### 6.2 文档同步

