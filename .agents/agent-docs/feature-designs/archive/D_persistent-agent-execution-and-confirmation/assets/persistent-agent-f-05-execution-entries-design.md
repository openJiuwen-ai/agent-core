---
title: Persistent Agent F_05 历史设计输入
type: reference
author: LasVie
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_05_execution-entries
---

# Persistent Agent F_05 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 执行入口与原生确认恢复。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_05_execution-entries](../../../../implementation-records/F_20261008_persistent-agent-execution-and-confirmation_entrypoints.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

## 2. 特性定义与设计

### 2.1 背景、目标与设计约束

PA-01～PA-04 已提供构造、实例隔离和协议基础，但宿主仍需业务入口来执行任务、接续确认和控制活动执行。直接调用原生 stream 既不能区分停止与取消，也不能保证收尾保存与业务结束事件按正确顺序发生。

本项的目标是在指定 Session / Request / Execution 内复用 DeepAgent 单轮执行，交接过程事件和最终回答，并在确认、控制、原生错误、存储失败及流关闭时保持真实结局。单轮允许多次模型和工具调用，不等于只调用一次模型。

成立条件如下：

- 宿主保证同一业务 Session 只有一个活动 Execution；每次提供新的空 runtime Session，业务 session_id 保持不变，显式注入 `NoopCheckpointer`。入口检查 checkpointer 类型，不替宿主调度。
- 原 Request 从执行到确认恢复、后续续做固定原版本 Spec；新的 Execution 使用新的上下文和实例。不能用 follow_up / steer 将排队消息插入活动任务。
- Spec 须显式 `enable_task_loop=False`，`subagents` 为空，`enable_async_subagent / enable_subagent_runtime / add_general_purpose_agent` 全为 false；配置声明与装配结果都检查，不静默改写发布配置。
- 运行状态仍读写当前 Session state，原生 pre_run、流关闭和取消收敛照常；NoopCheckpointer 只关闭存储恢复 / 保存，跨 Execution 的状态权威属于会话状态记录。
- 本项不实现 task-loop、子代理、换窗、文件投递或业务副作用重放。当前方案无需新增架构决策；超限最终答案后续如何交接由 PA-08 确定。

### 2.2 总体方案与设计取舍

执行入口是异步生成器，首次迭代才开始校验和运行。生成器启动内部 runner，runner 占用绑定实例并调用原生流；生成器仅转交 emitter 排入队列的事件。`abort_bound` 因此取消 runner，而不会把取消信号直接落在服务端消费任务内；runner 可吸收已接受的控制取消，继续保存和结束记账。

```mermaid
flowchart LR
    H["AgentServer 持续消费"] --> E["execute / resume 生成器"]
    E --> R["内部 runner"]
    R --> A["原生 DeepAgent<br/>stream_bound"]
    A --> R
    R --> S["会话状态接缝<br/>load / assemble / save"]
    R --> M["EventEmitter"]
    M --> C["CommitPort.record"]
    M --> Q["展示队列"]
    Q --> E
    B["独立控制任务<br/>abort_persistent_request"] --> K["ExecutionControl<br/>首次原因 / fatal / 结局锁定"]
    K --> R
    B --> A
```

箭头表示调用或事件传递；会话接缝是真实实现待接入的内部协议，CommitPort 的持久化和投递保证由宿主兑现。图中的控制不直接产生结束事件。

| 选择 | 依据与代价 | 排除的方案及原因 |
| --- | --- | --- |
| runner 与消费生成器分离 | 让取消落在可收尾的执行任务内；需维护队列和取消等待 | 在服务端消费任务中直接运行原生流：取消可能打断宿主业务代码，入口无法完成收尾 |
| 业务控制包装 `abort_bound` | 控制原因在构造前即可登记，结束事件只有一个写入者 | 服务端直接调用内部 abort_bound：拿不到内部实例，也无法表达 cancel / stop 的区别 |
| 预算拒绝用结构化 force-finish | 原生循环返回原因标记，入口统一判定结局 | 模型前 Rail 直接抛预算异常：可能被原生转换为普通错误，丢失预算分类 |
| 未接入状态组件时明确拒绝 | 不让无记忆执行伪装成有效任务 | PA-10 接入前退回空窗口：违背加载失败不能降级的约束 |
| 交互转换归 PA-09 | PA-05 只匹配等待现场并组装 InteractiveInput | 在 PA-05 复制原生载荷转换：职责重复、易与确认策略分叉 |
| 超时由 ConfirmReply.outcome 与标记文本表示 | 保持共享 AskUserPayload 类型，标记生成待 PA-09 | 为超时扩展原生 AskUserPayload：不属于本项职责，也无须改共享类型 |
| 原生退出后同步锁定控制 | 控制截止与结局一致；锁定仍不能证明保存成功 | 保存期间继续接受控制：原因变成 cancel / stop，实际终态却仍按原生结果，产生矛盾 |

### 2.3 公共入口与输入契约

三个入口由[外层包](../../../../../../openjiuwen/harness/persistent_agent/__init__.py)懒加载导出；内部实现位于 [entries.py](../../../../../../openjiuwen/harness/persistent_agent/execution/entries.py)。以下是调用契约概览，不要求源码签名逐项带类型注解。

```text
execute_persistent_request(spec, context, inputs: RequestInput) -> AsyncIterator[AgentEvent]
resume_persistent_request(spec, context, confirm_reply: ConfirmReply) -> AsyncIterator[AgentEvent]
abort_persistent_request(context, *, reason: "cancel" | "stop") -> None  # async
```

| 对象 / 字段 | 本入口消费的约束 |
| --- | --- |
| RequestInput | kind、text、source、reply_target、attachment_refs、continue_instruction；完整字段约束见 S_01 / request.py |
| kind / source | group_message 必须有 GroupMessage；direct_message 必须有 DirectMessageSource；scheduled 的 source 为空 |
| DirectMessageSource | message_id、sender_id、sender_name、带时区 received_at；接收时间归一化 UTC |
| attachment_refs | 默认空元组，最多 128 项受控引用；引用本身不授予读取权限 |
| continue_instruction | 可选非空白指示，仅上下文有 recovery_ref 时合法；当前 recovery_ref 路径仍整体拒绝 |
| ConfirmReply.responses | 1～64 项，tool_call_id 不重复；按 kind 区分 permission / answer |
| PermissionResponse | approve / approve_for_session / reject，可附最多 4096 字符 feedback；不接受永久允许选项 |
| AnswerResponse | answered 至少有一个回答；timed_out 不带回答；answers 以原问题文本为键，最多 64 项，允许部分回答 |

直接构造非法值对象抛 Pydantic ValidationError；入口重新校验并包装为对应 BaseError。输入值不包含第二套运行时依赖或授权状态。

#### 2.3.1 关键运行类、函数与扩展接口定义

以下按 2026-10-12 当前实现补齐定义。实现模块前缀为 `openjiuwen.harness.persistent_agent`；三个正式入口由外层导出，运行类及 seams 接口均为内部接缝。源码未注解的参数保持未注解，其要求在说明中给出。

| 类 / 来源 | 变更、关系与构造 | 关键状态、生命周期与职责 |
| --- | --- | --- |
| [execution.control.ExecutionControl](../../../../../../openjiuwen/harness/persistent_agent/execution/control.py) | 新增 dataclass；ConstructionBinding 默认组合一个新实例 | abort_reason / fatal / emitter / stop_settled 初始 None，outcome_locked=False；本 Execution 的控制信号，不序列化、不代表持久化回执 |
| [execution.emitter.EventEmitter](../../../../../../openjiuwen/harness/persistent_agent/execution/emitter.py) | 新增；`__init__(self, execution: ExecutionContext, commit, control: ExecutionControl)` | execution 固定，commit 为注入的 CommitPort；`_seq=0`、新 asyncio.Lock、无界 `outbox: asyncio.Queue[AgentEvent]`；唯一 record 调用者，本次 runner 结束后由消费侧排空 |
| [execution.model_rail.PersistentModelCallRail](../../../../../../openjiuwen/harness/persistent_agent/execution/model_rail.py) | 新增，继承 DeepAgentRail；`__init__(self, binding: ConstructionBinding)` | `_binding` 固定，priority=10；通过 binding 取 emitter、预算与控制，模型调用 ID 放回调 ctx.extra，不在 Rail 建共享调用字典 |
| [execution.entries._Outcome](../../../../../../openjiuwen/harness/persistent_agent/execution/entries.py) | 新增内部 frozen dataclass | kind 必传，text=""、detail=None、intercepted=()；将原生结果映射为待保存的结局，不是业务持久状态 |
| [schema.request.RequestInput / ConfirmReply](../../../../../../openjiuwen/harness/persistent_agent/schema/request.py) | 新增公开 DTO，继承 ProtocolModel | 关键字字段构造，完整字段及源类型约束见第 2.3 节；输入不携带 Session 或端口，不新建宿主 Request |


公开独立函数的真实签名在 [entries.py](../../../../../../openjiuwen/harness/persistent_agent/execution/entries.py)：

```python
async def execute_persistent_request(spec, context, inputs) -> AsyncIterator[AgentEvent]:
    ...
async def resume_persistent_request(spec, context, confirm_reply) -> AsyncIterator[AgentEvent]:
    ...
async def abort_persistent_request(context, *, reason: AbortReason) -> None:
    ...
# execution.control 中：AbortReason = Literal["cancel", "stop"]
```

execute / resume 都是异步生成器，首次迭代才执行校验和启动 runner；spec 要求 PersistentAgentSpec，context 要求本次 PersistentBuildContext，inputs / confirm_reply 经 RequestInput / ConfirmReply 重新验证。它们交出已按 record 策略处理的 AgentEvent，而不是原生 chunk；关键记账成功与事件流结束、资源收敛分别确认。提前退出须 aclose / aclosing，关闭将取消并等待 runner，不等于调用 cancel 控制；服务端须消费到结束或异常。三个入口的输入错误、配置门禁、保存及清理异常见第 2.8 节，同 context 不可开始第二次正式执行。

abort 是需 await 的控制协程，返回 None 只说明本次控制路径已返回；首次有效原因生效，重复 / 晚到返回，native 停止异常可传播。接收控制前可能尚无 Agent；正式 runner 的结局、记录保存及事件记账仍由 execute / resume 完成，控制期间的共享 Future 防止停止与清理重叠。

| 内部独立函数 / 完整签名 | 输入输出及设计作用 |
| --- | --- |
| `async _run_native(agent, context: PersistentBuildContext, native_input) -> _Outcome` | 消费 stream_bound 的原生事件并映射为结局；fatal 重新抛出，控制在原生退出后锁定；普通运行异常可转 error |
| `async _finish(context: PersistentBuildContext, store, outcome: _Outcome, reply_target: str \| None, last_group_message_id: str \| None) -> None` | 候选交接 → store.save → paused / final；超长完整答案放 ExecutionEnding.pending_answer，保存失败阻止结束记账；不是事务回滚。**2026-10-14 起**签名增加 `spec`，先按 [F_18](../../../../implementation-records/F_20261014_persistent-agent-result-handoff_replies-and-files.md) 整批准备并交出候选（含 `share_file` 文件），不再使用 pending_answer |
| `_native_resume_input(context: PersistentBuildContext, reply: ConfirmReply, waiting, adapter) -> InteractiveInput`（同步） | 复核 WaitingScene、Request、工具调用及问题键，调用 adapter.to_native 后按 tool_call_id 写入新 InteractiveInput；非法匹配为 INPUT_PARAM_ERROR |
| `async _drive(control: ExecutionControl, runner) -> AsyncGenerator[AgentEvent, None]` | 创建独立 runner Task 并转发 outbox；自然结束传播 runner 异常，提前关闭取消并等待其清理；本函数不再次 record |

扩展接口及载体定义在 [execution/seams.py](../../../../../../openjiuwen/harness/persistent_agent/execution/seams.py)。WaitingScene(request_id, reply_target)、LoadedRecord(waiting=None, last_group_message_id=None)、WindowAssembly(native_input, last_group_message_id=None)、ExecutionEnding(outcome, request_id, reply_target, output_refs=(), pending_answer=None, last_group_message_id=None) 均为 frozen dataclass（2026-10-14 起 ExecutionEnding 去掉 pending_answer，增加交接摘要字段，见 [F_18](../../../../implementation-records/F_20261014_persistent-agent-result-handoff_replies-and-files.md)）；参数类型和生成构造定义见源码，含义见第 2.4～2.6 节。

| 内部 Protocol 的完整方法 | 实现方、调用条件、完成及失败约束 |
| --- | --- |
| `async SessionStateStore.load(self, context: PersistentBuildContext) -> LoadedRecord` | PA-10：把最新白名单记录写入新 Session，无历史可返回空 LoadedRecord；入口验证返回类型，加载异常 / 错形状为 RUNTIME_ERROR（2026-10-14 起记录无效时为 DEEPAGENT_CONTEXT_PARAM_ERROR 并原样透传，见 [F_17](../../../../implementation-records/F_20261013_persistent-agent-execution-context_session-state.md) D-04） |
| `async SessionStateStore.save(self, context: PersistentBuildContext, ending: ExecutionEnding) -> None` | PA-10：整理窗口并一次保存记录；入口 await 成功后才记结局，异常为 RUNTIME_ERROR，不降级空保存 |
| `async WindowAssembler.assemble(self, context: PersistentBuildContext, request: RequestInput, record: LoadedRecord) -> WindowAssembly` | PA-06：load 后追加带 WINDOW_PART_KEY 标记的执行头 / 临时背景，返回原生输入；非 BaseError 包装为 RUNTIME_ERROR，错类型拒绝 |
| `async GroupMessageReader.recent_messages(self, context: PersistentBuildContext, *, after: str \| None = None, trigger_message_id: str \| None = None) -> GroupMessagesResult` | PA-23：游标后新消息及连续性背景，排除触发消息；当前 F_07 直接调用 GroupChatPort，不通过此接口 |
| `NativeReplyAdapter.to_native(self, response: PermissionResponse \| AnswerResponse, request: InterruptRequest) -> Any`（同步） | PA-09：合法响应转为原生中断输入值，不创建新任务正文；等待场景及工具 ID 由入口先校验，适配器异常可传播 |

获取接口分别为 `session_state_store(context: PersistentBuildContext) -> SessionStateStore`、`window_assembler(context: PersistentBuildContext, *, chain_limit: int | None = None) -> WindowAssembler`、`group_message_reader(context: PersistentBuildContext) -> GroupMessageReader`、`native_reply_adapter() -> NativeReplyAdapter`，均为同步内部函数。当前 `session_state_store` 返回 PA-10 的正式实现，`window_assembler` 返回 PA-06 / PA-18 共用组装器，入口传入 Spec.continuation_chain_limit（注入 KnowledgePort 时抛 CONFIG_PARAM_ERROR；注入 GroupChatPort 时仍需要 PA-23 群消息读取）。`continuation_support(context) -> None` 是 PA-18 正式入口门禁，在 PA-12 归档查询接入前明确拒绝；`group_message_reader`（PA-23）仍拒绝；`native_reply_adapter`（PA-09）返回正式回复映射器，回复转换与验收边界见 [S_05](../../../../specs/S_20261028_persistent-agent-confirmation-and-continuation.md) 和 [F_24](../../../../implementation-records/F_20261024_persistent-agent-execution-and-confirmation_permission-resume.md)。WindowAssembler.assemble 的共享签名、值对象和标记不变，权威定义在 schema/integration.py，seams.py 兼容再导出。宿主 record / budget 仍复用 F_02 的契约，新增可选执行链接口由 [S_02 第 4.3.1 节](../../../../specs/S_20261028_persistent-agent-events-and-result-handoff.md) 与 [F_20](../../../../implementation-records/F_20261015_persistent-agent-execution-log-and-resume_crash-and-pause.md) D-06 定义，不新增执行权或控制端口。

### 2.4 执行与确认恢复流程

#### 2.4.1 新 Request 的 execute

本节的参与判断分支只适用于新 Request。PA-18 合法续做跳过群参与判断，先处理本 Request 的过期等待现场，再复用后续原生执行与收尾；流程、前序关系及正式入口门禁见 [F_20](../../../../implementation-records/F_20261015_persistent-agent-execution-log-and-resume_crash-and-pause.md)。发起续做不要求模型继续操作，模型仍可根据证据结束任务。

1. 校验 Spec 模式、上下文 / NoopCheckpointer、RequestInput、recovery_ref 和群端口存在性。
2. `_start` 创建本 Execution 的 emitter，拒绝已有 emitter 的上下文。首次迭代启动 runner。
3. 群消息先执行 PA-07 独立判断。终结分支直接返回；respond / intervene 保留决策事件 ID，继续任务路径。私聊和定时任务跳过判断。
4. 取得会话状态记录与窗口组装接缝。getter 未接入即拒绝；群判断已经产生的事件不撤销。
5. 构造原生 DeepAgent，复核实际装配模式，记 `execution.started`；群参与路径附 `decision_event_id`。
6. `load(context)` 将最新会话记录写回新 Session，返回 LoadedRecord；随后 `assemble(context, request, record)` 返回 WindowAssembly。
7. `_run_native` 首先检查已接受的控制原因，然后经 `stream_bound` 运行原生流并映射事件。提前到达的控制会阻止原生模型 / 工具运行，但当前顺序仍会先加载和组装；不能表述为跳过全部前置工作。
8. 判定并同步锁定结局。非空白最终回答满足容量时交出 message 候选；超限处理见第 2.6 节。
9. 调用 `save(context, ending)` 整理并保存会话记录，然后记 `execution.paused / execution.final`，最后 `close_bound` 清理实例资源。

```mermaid
flowchart TD
    V["基础校验 / 建立 emitter"] --> G{"群消息？"}
    G -->|"是"| J["PA-07 独立参与判断"]
    J -->|"忽略 / 判断失败 / 预算暂停"| T["记结束事件<br/>不构造、不读写窗口"]
    J -->|"回应 / 插话"| P["取得 store / assembler"]
    G -->|"否"| P
    P --> A["构造并复核模式<br/>记 started"]
    A --> L["load → assemble"]
    L --> N["检查控制 → 原生 stream"]
    N --> O["判定并锁定结局<br/>必要时交出候选"]
    O --> S["整理 / 保存记录"]
    S --> F["记 paused / final"]
    F --> C["关闭绑定资源"]
```

图展示接缝可用后的编排；getter、加载、组装、保存、关键记账或清理失败按第 2.8 节退出。`_start` 后即使尚未构造或没有业务事件，上下文也不能重复进入入口；构造已 claim 的上下文同样不可复用。

PA-06 加载后的兜底检查若发现等待中的调用或未配对工具调用，以校验拒绝结束且不追加内容。此拒绝晚于 `execution.started`，服务端不续做。已注入 GroupChatPort 的群消息先完成参与判断再取 PA-10 与组装相关接入点，其缺失可晚于判断事件；其他任务路径仍按前置门禁处理。

#### 2.4.2 确认恢复的 resume

恢复使用新的 Execution、Session、上下文和实例，仍属于原 Request 和原 Spec。入口先校验模式、隔离和 ConfirmReply，取得 store / NativeReplyAdapter 后建立 emitter、构造实例并加载记录，再校验：

- LoadedRecord.waiting 为 WaitingScene，所属 request_id 与执行上下文一致。
- Session 中存在原生 ToolInterruptionState；每项 tool_call_id 属于当前等待的交互请求。
- answer 只能回复提问，答案键不得超出原问题集合；permission 不能回复提问。DTO 已阻止重复 ID，但入口不要求一次答齐所有交互或所有问题。

匹配后调用 `adapter.to_native(response, request)`，按交互 ID 更新 InteractiveInput，再运行原生流。回复目标取 WaitingScene.reply_target；结束保存沿用加载时的群消息游标。恢复不调用 WindowAssembler、不读取新群背景、不追加执行头或任务消息，也不重复记 started。

无效回复不记业务事件、不保存、不改变已持久化等待现场；校验可能发生在新实例构造和加载之后，不能宣称完全没有构造或内存状态写入。实例仍清理，已使用上下文不可重用。发起人鉴权属于宿主，入口结构校验不能替代鉴权。

权限批准、会话记住、拒绝、未回答及超时标记到原生 ConfirmPayload / AskUserPayload 的转换由 PA-09 实现。现有测试 ReplyAdapter 只处理权限批准 / 拒绝，不证明 approve_for_session、主动提问或超时已端到端接入。

### 2.5 事件出口、预算与工具守卫

[EventEmitter](../../../../../../openjiuwen/harness/persistent_agent/execution/emitter.py)是本 Execution 唯一 `record` 调用者。在锁内按顺序分配 local_seq、构造 AgentEvent、await CommitPort.record，再排入展示队列。字段身份、event_id 和重传冲突由 S_02 维护；服务端消费生成器时不再次记同一事件。

- `tool.intent / execution.paused / execution.final` 为关键事件：记账失败登记首个 fatal 并抛运行异常，不把失败事件交入展示队列。
- 普通事件失败只记诊断，仍交入展示队列；展示不证明事件已保存，也不能用序号缺口推断业务未发生。
- final 成功前候选可靠保存的检查属于宿主 CommitPort，不能因 output.proposed 普通记录失败而删除 output_refs 后假装完成。

| 来源 | 事件与处理 |
| --- | --- |
| 新任务开始 | execution.started，goal 为任务正文；群参与路径含决策引用 |
| 原生 llm_output.content | reply.delta；按两条容量限额拆分，空字符串不产出 |
| 模型正文与工具调用同时出现 | progress.updated，使用正文去空白后的前 500 字符，表示中间结论 |
| 已准入模型调用完成或失败 | model.completed，含 model_call_id、配置版本及真实 / 未知用量 |
| 原生 __interaction__ 片段 | 收集交互 ID、工具名及参数摘要，供 awaiting_confirmation 负载使用 |
| 最终非空白回答 | output.proposed，share_mode=message、target_ref=reply_target |
| 执行结束 | execution.paused / execution.final |
| 协同生产者 | participation.decided 归 PA-07；tool.intent / tool.completed 归 PA-15；window.switched 生产者归 PA-11，仍待接入 |

[PersistentModelCallRail](../../../../../../openjiuwen/harness/persistent_agent/execution/model_rail.py)由 PersistentAgentSpec.resolve_parts 装配；没有正式 emitter 时不执行预算与事件逻辑。它使用 before_invoke、before_model_call、after_model_call、on_model_exception、before_tool_call 五个钩子（before_invoke 为 PA-10 新增，见第 5 条）：


before_invoke 同时通过 ReActAgent.set_final_request_check 为本实例注入上述最终检查；core 接缝默认关闭，不依赖 Persistent 类型，完整定义和待 core 维护者评审的边界见 F_20 D-09。独立的群消息参与判断仍单独使用预算端口，不经过这一原生接缝。

模型 Rail 优先级为 10；当前既有排序中高值先执行，它位于其他常用模型前钩子之后。不能仅凭数值宣称未来任何自定义 Rail 都不会排在它后面。PA-15 的 before_tool_call 优先级为 5，在控制守卫与权限 / 中断判定之后，并在意图等待返回后再次检查控制；旧文“PA-15 尚待接入、与工具守卫同为 10”的说明已不适用。完整工具策略和原生幂等重试边界由 F_15 / S_08 唯一维护。

### 2.6 容量与结局判定

#### 2.6.1 事件容量与无损文本

所有事件同时受 `TEXT_MAX_CHARS=65536` 和 `EVENT_MAX_BYTES=262144`（256 KiB）约束；后一限额计入完整规范 JSON 的身份、序号、时间、目标及转义开销。65536 个四字节字符已经耗尽正文之外的空间，控制字符还可能每个转义为 6 字节，因此不能只检查字符数。

- emit_text 为 reply.delta 选择满足两条限额的最长前缀，按 Python 字符边界拆分；片段拼接与原文一致，包括空格、换行和制表符。
- emit_if_fits 用于最终回答；只有正文及完整事件都能容纳才编号、记账并展示，否则返回 None。（2026-10-14 已由 [F_18](../../../../implementation-records/F_20261014_persistent-agent-result-handoff_replies-and-files.md) 的最终回答分段替代。）
- 容量试探不调用 record、不消耗正式 local_seq；使用下一事件的序号与同一时间，正文替换为单字符 x。可用正文空间等于字节限额减去占位事件大小再加 1，按正文规范转义字节数精确比较。
- 非法代理字符等字段错误不是容量超限，按真实事件校验规则抛出，不能吞为暂停。

#### 2.6.2 结局优先级与结束信息

| 优先级 | 条件 | 结果 |
| --- | --- | --- |
| 1 | 原生退出时控制对象已有 fatal | 抛原致命异常，不降级为 paused(error)，不进入普通结局的保存和结束记账；其他阶段已成功写入的事实不回滚 |
| 2 | 锁定前接受 cancel / stop | 分别 final(cancelled) / paused(stopped)；由 runner 接住控制引起的原生取消并收尾 |
| 3 | 已收集被拦截交互片段 | paused(awaiting_confirmation)；以交互 ID 作为 tool_call_id |
| 4 | 原生结果为 persistent_pause | 按 Rail 标记产生 paused(budget_denied) 或 paused(error) |
| 5 | 原生结果为 answer | final(completed)；非空白正文先交候选并写 output_refs，空白正文没有候选 |
| 6 | 原生 error、异常、迭代耗尽、无结果或其他未识别结果 | paused(error)，错误文本不作为回答 |


`output_id` 由 execution_id 加 final-answer 标识派生 SHA-256，取 `out_` 加前 32 位十六进制，同一 Execution 稳定。最终答案取外层 DeepAgent 在 after_invoke 后交出的 answer，不使用模型片段拼接或中间结论作为权威答案。

如果最终答案超出字符或完整事件字节限额，入口改判 paused(error)，不交残缺候选，将完整正文写入 ExecutionEnding.pending_answer，再按“保存 → 暂停记账”收尾。原生窗口只含模型原始回复，可能没有 after_invoke 改写的答案，因此 pending_answer 必须原样保存，后续交接不能重跑已完成业务。此降级只适用于容量超限；字段错误、保存失败和关键记账失败仍抛异常。

**2026-10-14 替代说明：** 上述两段（按 execution_id 派生 output_id、超限改判 paused(error) 并保存 pending_answer）已由 [F_18](../../../../implementation-records/F_20261014_persistent-agent-result-handoff_replies-and-files.md) 替代：身份在 Request 范围内按内容派生，超长回答拆成有序分段后照常 completed，改写后的正文以 `handoff_text` 消息保留在窗口中；本节第 5 行“非空白正文先交候选”的结局规则不变，另增加登记文件的交接与整批准备失败的处理。

`redact_arguments` 对解析成字典 / 列表的参数递归处理，键名包含 password、secret、token、key、credential、authorization（忽略大小写）的值替换为 `***`，摘要受文本限额约束，PA-15 复用它（2026-10-14 起本函数不再截断，长度由调用方限制：PA-15 截取 500 字符，确认事件按 [F_18](../../../../implementation-records/F_20261014_persistent-agent-result-handoff_replies-and-files.md) D-13 的容量预算截断并标记）。不能把该函数描述成任意文本的秘密检测：无法解析为 JSON 的字符串仅 strip / 限长，公开展示仍需宿主授权和脱敏。

### 2.7 控制、流关闭与资源生命周期

ExecutionControl 随上下文创建，保存首次 abort_reason、首个 fatal、emitter、stop_settled 和 outcome_locked。控制入口校验 reason / context 后调用 request_abort；同种或不同原因重复到达都忽略，保留首次接受值。

原生流退出、结果确定时，`_run_native` 通过 `_lock` 同步调用 lock_outcome；最后检查控制与锁定之间没有 await。锁定后的控制不改变原因、不调用 abort_bound；保存或结束记账仍可失败。进入 `_run` 的执行体异常退出时，该包装在异步清理前也锁定，保留原异常和已接受原因，不额外产生终态。群判断或 getter 拒绝发生在 `_run` 之前，尚未构造正式实例，不经过这段清理包装。

实例尚未构造时只登记原因；已构造且没有关闭 / 停止时，由独立控制任务调用 abort_bound，取消活动原生调用；未进入调用则让绑定拒绝后续调用。控制入口不发事件，返回不等于原生退出、工具收敛或记录已保存。

abort_bound 等待原生 abort 时绑定处于 stopping，不能同时 close_bound。控制入口先发布 stop_settled 完成信号，runner 清理前等待该信号，避免停止与资源释放重叠。内部 NativeStreamTaskLifecycle 还保护原生后台生产者的取消、Session 收尾与重复取消等待，绑定占用不在生产者退出前释放，详见 F_03 / S_07。

服务端须持续消费至流自然结束 / 异常，收到 final / paused 后仍需等待清理。前端断开仅停止展示订阅，不能关闭业务生成器。若宿主提前 aclose 或取消消费任务，转交生成器的 aclosing 会关闭内层 `_drive`，取消仍运行的 runner，并以 shield 等待它收敛；没有已接受控制原因时按异常退出，不主动保存或合成结束事件。

流关闭可能发生在候选、保存或结束记账已经部分成功之后，不能无条件说“没有任何记录”。结束事件已成功而清理失败时，入口仍抛运行异常，宿主须保留已有结局，不重做任务；若先前已有异常，清理失败只记诊断，不覆盖原异常。当前没有跨步骤事务、超时自动接管或强制终止所有外部工具的保证。

### 2.8 错误语义与持久化失败窗口

| 失败位置 | 对外结果 | 已生效事实与后续责任 |
| --- | --- | --- |
| Spec 类型、未开放模式、recovery_ref、群端口缺失、getter 未接入 | DEEPAGENT_CONFIG_PARAM_ERROR | 基础校验在事件前；群判断之后 getter 拒绝可已有判断事件 |
| 上下文类型、NoopCheckpointer、上下文复用 / 绑定不合法 | DEEPAGENT_CONTEXT_PARAM_ERROR | 不把失败上下文改绑为新执行 |
| RequestInput / ConfirmReply、continue_instruction、等待场景或回复匹配非法 | DEEPAGENT_INPUT_PARAM_ERROR | 回复匹配错误不保存、不记业务事件；新实例可能已加载和清理 |
| load 异常或非 LoadedRecord 返回 | DEEPAGENT_RUNTIME_ERROR | execute 可能已有 started；不调用原生模型，不退回空窗口 |
| assemble 异常或非 WindowAssembly 返回 | 既有 BaseError 原样保留，其他错误为 DEEPAGENT_RUNTIME_ERROR | 不运行半组装窗口 |
| 普通原生运行错误 | paused(error) | 正常保存后关键记账，不能把错误正文当作 output.proposed |
| save 失败 | DEEPAGENT_RUNTIME_ERROR | 不记结束事件；候选可能已交出，宿主核对真实存储结果 |
| tool.intent / paused / final 关键记账失败 | fatal + DEEPAGENT_RUNTIME_ERROR | 尚未开始的模型 / 工具被阻止；关键事件不展示，不能假装普通暂停 |
| 清理失败 | 无原异常时为 DEEPAGENT_RUNTIME_ERROR；已有异常时仅诊断 | 已落盘结局保留；旧执行收敛前不能安排同 Session 后继 |

普通事件或预算 report 失败只记诊断，不阻止业务结局。字段 DTO 校验遵循原错误边界；`_finish` 中的 ValidationError 包装为运行异常，不能笼统承诺所有位置都统一包装。原生内部可能捕获 Rail 异常，入口仍在原生退出后检查 fatal，重新抛首个致命异常。

收尾有三个独立确认点：候选交接 → 会话记录保存 → paused / final 记账。保存成功而结束记账失败、或结束记账成功而清理失败，均不是“全部回滚”。入口异常后宿主先查本 Execution 已保存结局；没有结局且没有主动停止 / 取消事实时，按 S_05 的续做条件处理，不能见异常就整段重跑。候选发送失败只重试交接，不重开业务执行。

### 2.9 独立验收要求与共享验证点



来源验证点位于当前[架构设计第 12.2.1 节](../../../../architecture/harness/persistent-agent/architecture.md#1221-尚未验证的重要前提与实现验证点)，旧引用“附录 C 验证点 5”已失效。

| 来源 | 本项对应 | 主责 / 协同与联合节点 | 验收边界 |
| --- | --- | --- | --- |
| 验证点 1～3：中断序列化、回复转换、窗口尾部 | PA-05-V-06 消费与编排子范围 | PA-09 / PA-10 主责真实适配和持久化，PA-05 协同；M1 | 替身在内存中搬运中断对象不证明序列化；task-loop / 子代理仍关闭，完整结论由主责维护 |
| 验证点 4：正常流将上下文写回 Session | PA-05-V-02、V-08 | PA-10 主责状态保存，PA-05 协同；M1 | 入口及 Session state 可观察不等于真实后端可靠保存 |
| 验证点 5：停止现场与不完整工具调用 | PA-05-V-09、V-07 | PA-10 / PA-18 主责完整保存与安全续做，PA-05 提供模型中途停止证据；M1 / M2c 按各自子范围汇合 | 只覆盖模型调用中止；工具执行中途停止、残缺调用整理及副作用查证仍未完整验证 |

本项无独立页面，前端独立验收不适用。真实确认卡片、前端断开后任务继续、发送和调度验证在 AgentServer 与对应联合节点完成，不能从本表组件场景推导产品可用。

## 3. 依赖、接入与联合交付

### 3.1 开工硬前置与局部关系

PA-05 的最小硬前置是 PA-02 的原生构造产物和 PA-04 的当前调用 / 事件 / 端口契约。PA-03 绑定接缝是既有复用基础；完整 WindowStore、交互适配、文件发送和 AgentServer 不作为本项组件开发的新增硬前置，可以按相同契约用替身验证。

以下是 PA-05 的局部视图，仅表达其开工依赖与 M1 汇合，不替代总计划覆盖 PA-01～PA-26 的完整关系图；省略其他特性间硬前置及 M2 后续关系。

```mermaid
flowchart LR
    P02["PA-02 原生构造"] -->|"构造产物"| P05["PA-05 执行 / 恢复 / 控制"]
    P04["PA-04 当前契约"] -->|"调用 / 事件 / 端口契约"| P05
    P03["PA-03 绑定与隔离"] -.->|"既有隔离基础"| M1{"M1 可执行任务"}
    P02 -.-> M1
    P05 -.-> M1
    P06["PA-06 窗口组装"] -.-> M1
    P08["PA-08 结果交接"] -.-> M1
    P09["PA-09 确认适配"] -.-> M1
    P10["PA-10 状态保存"] -.-> M1
    H["外部：AgentServer 真实端口与调度"] -.->|"真实联调"| M1
```

实线是 PA-05 开工硬前置，虚线是联合验收参与。能力集成汇合不等于所有参与方必须等待彼此才能开工。共享文件 entries.py / spec.py 的改动需协调，但不因此改变契约依赖。

### 3.2 实现位置与内部接缝



窗口消息元信息使用 `WINDOW_PART_KEY=persistent_window_part`。PA-06 写 execution_header / temporary_background，PA-10 保存前分别保留并压缩为一行 / 删除；无标记消息按普通窗口内容保留。等待确认时末尾未完成工具调用不动，结束标记放记录元信息，完整整理契约见 S_03。PA-05 只传递这些协议，不自行定义第二套窗口格式。

共享值对象、标记和协议定义在 `schema/integration.py`，`seams.py` 保留 getter 并兼容再导出。群读取接缝为 `recent_messages(context, *, after=None, trigger_message_id=None)`：增量与触发消息之后至本次读取上界的回补合并去重，排除触发消息；使用 `scanned_through` 作为可信游标。PA-10 对停止后缺失结果的调用补 `stopped_tool_placeholder`，不能把补位当作真实成功或失败；正常等待确认不补位（2026-10-14 起补位覆盖停止、取消和执行中报错，文案为“结果未取得，实际效果需核实”，见 [F_17](../../../../implementation-records/F_20261013_persistent-agent-execution-context_session-state.md) D-06）。

### 3.3 M1 开放条件与兼容核对

M1 汇合 PA-02～PA-03、PA-05、PA-06、PA-08、PA-09、PA-10 与 AgentServer。须用真实实现验证私聊 / 定时执行、状态跨 Execution 加载保存、取消 / 停止、确认恢复及本 Session 记住 / 超时，连同预算、普通日志缺口、关键失败、候选保存、实例隔离和清理。


2026-10-12 的文档重构只改设计记录，不迁移配置、会话状态或公开接口；2026-10-14 的修复只改变控制拒绝的工具消息，见附录 A.2。原 PA-01 构造测试已从“执行入口尚未导出”改为检查三个入口导出；导出存在仍不表示生产执行开放。个人版默认 checkpointer / DeepAgent 行为沿用共享实现，不通过修改全局配置获得隔离。普通绑定、直接原生调用不能替代业务入口的预算、记账和结局保证。

