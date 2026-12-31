# 三方 Agent Harness 接入协议

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/harness_protocol` |
| 协议版本 | `1.0` |
| 最近一次修订日期 | 2026-09-18 |
| 关联 feature | `F_94_external-harness-protocol.md`、`F_113_external-harness-builtin-model-selection.md` |

## 范围与边界

本 spec 定义三方 Python Agent Harness 接入 OpenJiuwen 所需实现的 provider-neutral 行为协议。
它独立于 single-agent/team 编排；具体 runtime adapter 负责把协议投影到各自宿主行为面。本协议不定义
当前 Claude Code、Codex 或 subprocess backend 的迁移方式，也不改变现有 spawn/config schema。

`HarnessProtocol` 是完整、multi-turn、并发安全的 Harness 契约，不是单 model call、
单 turn handle 或厂商通知流。第三方可以直接实现该协议；框架未来也可提供 managed base，
把更低层的 turn driver 提升成该协议，但低层 driver 不属于本公共 SPI。

## 统一术语

```text
Session
└── Turn          一次外部输入 -> 一次稳定外部输出
    └── Step       一次 Agent Loop 控制循环
```

原先表示原子执行动作的 Step 概念不属于本版协议。工具调用、命令、文件变化和子 Agent 仍可作为普通
provider item 被观测，但不构成协议层级。

`Round` 只用于 multi-agent 协作或协议阶段，一个 Round 可以包含多个 Agent 的 Turn。单 Agent
Harness 边界必须使用 `turn_id`、`TurnLifecycleEvent`、`TurnEventKind` 和 `turn_events()`；不得为旧的
Round 误用提供公共别名。

## 不变量

1. 一个 Harness 实例只代表一个 agent；宿主 session 与 provider session 使用不同标识。
2. 所有 public command 都可被不同协程并发调用；实现内部序列化状态转换。
3. `start` 开启一个 cycle 并结算到 IDLE；`stop` 幂等、关闭 events、结算到 TERMINATED。
4. `events()` 与 `turn_events()` 是同一逻辑单消费者流的持续/单 Turn 视图，不能并发消费；
   信封 `sequence` 严格递增。
5. 每个 Turn 有且只有一个 STARTED 和一个 terminal event；PAUSED/RESUMED 是同一 Turn 内的非终态
   转换，terminal event 必须携带状态匹配的 `TurnResult`。
6. `send` 只确认接受，不等待执行完成，并在 receipt 中返回该输入关联的 `turn_id`。
7. Harness 可选行为以 `HarnessCard.capabilities` 声明；Card 同时声明 compatible protocol
   versions 和 required/optional `HostCapability`，start 前必须完成协商，缺必需能力不得降级。
8. events 是观测面；interactions 是 SDK 请求/响应控制面；hooks 是生命周期策略控制面。
9. checkpoint 由 provider 解释，必须有版本、可 JSON 序列化、绑定 `agent_id`、携带幂等 ID 和
   单调 sequence，且不得包含凭据。
10. protocol 包不依赖任何可选厂商 SDK。
11. 跨协议 JSON 值构造时递归校验、复制和冻结；禁止 NaN/Infinity、任意 Python object 和可变别名。
12. event buffer 有界，retention 由 payload 推导；REQUIRED event 永不丢弃。

## 接口契约

### HarnessProvider

Provider 暴露静态 Card，并通过 `create(config)` 校验 provider-owned 配置、返回未启动 Harness。
构造期不连接网络、不启动进程、不绑定 event loop；运行资源在 `start` 创建。

### HarnessProtocol

| 成员 | 语义 |
|---|---|
| `card` | provider identity、implementation/protocol compatibility、harness/host capabilities |
| `state` | 当前 `HarnessState` |
| `provider_session_id` | provider-native conversation/thread/session id |
| `start(context)` | 绑定 agent 身份、宿主服务和恢复检查点并启动 cycle |
| `stop()` | 终止运行、释放资源、关闭 event stream；幂等 |
| `event_buffer_config` | 有界 capacity 与 overflow policy |
| `events()` | cycle-long ordered `HarnessEventCursor`；单消费者、可 `aclose()` |
| `turn_events(turn_id=None)` | 指定下一 Turn 的有限 cursor；包含 STARTED 和 terminal event |
| `send(input, mode)` | 接受 AUTO/STEER/FOLLOW_UP 命令并返回 receipt |
| `abort(mode)` | graceful/force abort；能力 gated |
| `pause()` / `resume()` | warm/cold paused-turn continuation；能力 gated |
| `export_checkpoint()` | 返回最新 `HarnessCheckpoint` 快照；不替代主动保存 |

### HarnessModelControl（可选）

模型控制是与 `HarnessProtocol` 并列的独立可选 Protocol，不是它的成员——往 runtime_checkable
Protocol 加必需方法会让既有三方实现不再结构一致。宿主先查 `card.supports(...)` 再调用；未声明对应
capability 的实现抛 `UnsupportedHarnessCapabilityError`。

| 成员 | capability | 语义 |
|---|---|---|
| `list_models()` | `MODEL_DISCOVERY` | 返回 `tuple[ModelOption, ...]`。已启动读活会话；未启动按 provider 配置做一次临时握手。不发模型请求 |
| `set_model(selection)` | `MODEL_SELECTION` | 切换后续 Turn 的模型和/或推理强度。IDLE 时立即应用；有 Turn 运行时暂存（多次调用按字段合并），在下一个 Turn 开始前应用；**运行中的 Turn 不换模型**；本 cycle 内 provider 重连后保持。未启动或已停止时抛 `HarnessStateError` |

- `ModelSelection(model, effort)`：`None` 表示该字段保持不变，至少设一个。
- 创建前的模型由宿主以 `ModelChoice(model, effort, endpoint)` 表达：`endpoint is None` 是内置模型（厂商
  运行时自身登录 / 配置提供的模型），否则是宿主提供的 `ModelEndpoint(api_base, api_key, provider)`。
  provider 实现可选 SPI `ModelConfigProvider.model_config(choice, *, fallback=None) -> JsonObject`，
  返回并入 `create(config)` 的配置片段，不能跑的组合抛 `ValueError`；接收端点模型须在 card 声明
  `ENDPOINT_MODELS`。`fallback` 是认证失败时切换的备选模型，只交给声明 `AUTH_FALLBACK` 的 provider：
  回合以 `auth_required` 失败时，harness 在回退模型上恢复同一会话，先发 `ProviderInteractionRequest`
  （`request_type = AUTH_FALLBACK_REQUEST_TYPE = "auth_fallback"`）请宿主确认（落库），确认后发
  `ProviderEvent(event_type = AUTH_FALLBACK_EVENT_TYPE = "auth_fallback_activated")` 并重放本回合；
  宿主拒绝则回到主模型、回合保持失败。
- `ModelOption(model_id, display_name, description, efforts, default_effort, is_default, extensions)`：
  `efforts` 为空表示不可调；`default_effort` 必须属于 `efforts`；`extensions` 保留厂商目录字段。
- effort 是 provider 词汇（字符串），协议层不枚举。延后应用失败时，实现应发 WARNING
  `DiagnosticEvent`，而不是静默丢弃。

### Delivery

- AUTO：IDLE 时开启新 Turn；RUNNING 时排到 follow-up。
- STEER：注入 active Turn，要求 STEER capability；receipt 返回 active `turn_id`。
- FOLLOW_UP：接受时分配新 `turn_id`，在 active Turn terminal 后开启该后继 Turn。

## 三个独立通道

### Observation：HarnessEvent

`events()` 返回统一信封 `HarnessEvent`。`host_session_id`、`agent_id`、`sequence`、`timestamp`、
provider `provider_session_id`、`turn_id`、`item_id`、`correlation_id` 和 `causation_ids` 位于信封；载荷不重复
这些公共字段。`correlation_id` 聚合同一逻辑 trace；`causation_ids` 列出实际触发事件的消息/request，
支持同一 Turn 被多次 STEER。载荷包括：

- `OutputEvent`：稳定 `output_id` + content index，TEXT/STRUCTURED 表示，ANSWER/REASONING/SYSTEM
  channel，以及 DELTA/SNAPSHOT/FINAL operation；
- `ItemLifecycleEvent`：`item_type="step"` 表示一次 Agent Loop 控制循环；工具调用、命令、文件变更、
  子 Agent 等使用各自 item type，仅作为 provider item 观测；
  宿主声明 `HostCapability.MODEL_STREAM_OBSERVATION` 时，模型写出的每个输出项（reasoning、message、
  function_call 等）是一组以其类型为 `item_type` 的 item 事件：STARTED，仅 function_call 以 UPDATED
  分批携带参数，恰好一个 COMPLETED，`data["status"]` 说明结束方式；流中断、停止或 Turn 结束时也必须
  关闭。文本与 reasoning 仍以 `OutputEvent` delta 交付，不在 item 中重复。仅 Responses 模式的模型
  流式产生这些更新，使用 Chat Completions 或其他 API 时宿主收不到模型 item。未声明时不发出这些 item；
- `UsageUpdatedEvent`：标准化 token usage，显式区分 DELTA/CUMULATIVE；
- `ModelRequestEvent`：一次物理模型请求（请求消息、system instructions、工具定义、采样参数、回复、
  response id / finish reasons / time_to_first_chunk、本次 usage；usage 按 GenAI 约定，`input_tokens` 是整个 prompt，缓存命中
  是其中的细分），
  仅在宿主声明 `HostCapability.MODEL_REQUEST_OBSERVATION` 时发出；同一 Turn 内先于它引发的 item 与
  terminal event，被引发的 item 在 `causation_ids` 中列出其 `request_id`；无法观测请求本身时仍须
  以回复侧降级发出（`input_observed=False`），`input_messages` 的 `message_id` 在消息留在对话中时稳定；
- `StateChangedEvent` 和 `TurnLifecycleEvent`；
- `HookObservedEvent` 和 `DiagnosticEvent`；
- `ProviderEvent`：带 provider、event type、schema version 的 JSON 扩展。

`turn_events(turn_id)` 是对同一 observation channel 的串行有限封装：指定 ID 用于校验下一个尚未
消费的 Turn，不得把它实现为丢弃中间 Turn 的乱序选择器；无 ID 时选择下一个 STARTED。从 STARTED
（含）开始按全局顺序产出，到同一 Turn 的
FINISHED/ABORTED/FAILED（含）立即结束。PAUSED/RESUMED 保持相同 `turn_id`，不得结束有限流。
重复调用可消费连续 Turn；`events()` 与 `turn_events()` 不能同时处于消费状态。底层行为与 Claude
SDK 的 `receive_messages()`/`receive_response()` 相同，不要求实现建立第二份多播队列。
实现检测到第二个 active iterator 时必须抛 `HarnessStateError`，不能让两个 consumer 竞争
同一 queue。
cursor 正常 EOF 或显式 `aclose()` 都必须幂等释放 consumer lease。

如果 cycle 在找到下一个 Turn 前正常关闭，`turn_events()` 可以空结束；如果已经产出 STARTED 却未
产出对应 terminal event 就关闭，属于 `HarnessProtocolError`。

公共事件不依赖 `OutputSchema`，避免三方 SDK 消息在协议入口被过早压缩。现有
`ExternalHarnessMemberRuntime` 负责把 `HarnessEvent` 投影成内部 stream schema；该兼容投影不改变
协议事件仍为信息完整、可供其它 host 消费的权威表示。

Observation queue 必须使用正 capacity。`event_retention(payload)` 是 retention 的唯一来源：Turn/State/
Item lifecycle、delta、final、warning/error、provider/unknown event 是 REQUIRED；snapshot output 和
cumulative usage 是 COALESCIBLE；debug/info diagnostic 与 hook observation 是 BEST_EFFORT。队列满时
只能按 policy 合并/丢弃允许的类别；没有安全候选时阻塞 producer，不得丢 required event。

跨进程/第三方 wire 使用 `harness_event_to_dict` / `harness_event_from_dict`。信封包含稳定
`event_type + schema_version` discriminator；未知 type/version 解码为 `UnknownEvent` 并可无损重编码。

`TurnLifecycleEvent.result` 不允许 `Any`。terminal event 使用 `TurnResult` 表达 status、有序
message/content block、final/structured projection、termination/error、usage、精确货币微单位 cost、
timing 和 provider extension data。`messages` 是标准化完整输出；projection 只为简单消费者提供便利。

### Interaction：HarnessInteractionHandler

Provider SDK 在 active Turn 内发起且必须等待回答的请求，通过
`HarnessContext.interactions` 处理：

- `ToolApprovalRequest` / `ToolApprovalResponse`；
- `UserInputRequest` / `UserInputResponse`；
- `McpElicitationRequest` / `McpElicitationResponse`；
- `DynamicToolCallRequest` / `DynamicToolCallResponse`；
- 带 provider、request type 和 schema version 的 namespaced
  `ProviderInteractionRequest` / `ProviderInteractionResponse`。

请求可携带 Unix seconds 的 `deadline_at`。响应必须保持相同 `request_id`，且 response 类型必须与
request 类型配对；adapter 使用 `validate_interaction_response` 做统一校验。Provider 撤销请求时调用
幂等 `cancel(request_id, reason=...)`；Turn abort 和 Harness stop 返回前必须取消该范围内全部 pending
request。

Interaction host 能力按 `TOOL_APPROVAL`、`USER_INPUT`、`MCP_ELICITATION`、`DYNAMIC_TOOL_CALL` 和
`PROVIDER_INTERACTION` 分别协商，不使用一个粗粒度 HOST_INTERACTIONS 代替。Card 的 required 能力
缺失时 start fail-fast；optional 能力缺失时，具体请求必须安全 decline/fail，不能默认授权。
这些请求不能发到 events 后等待 event consumer 回写，否则会造成死锁、审批丢失和多消费者竞态。

### Hooks：HarnessHookDispatcher

before-prompt、before-tool、after-tool 与 on-stop 是 harness 生命周期上的宿主策略扩展。
Harness await hook 并使用返回值改写/拒绝执行；`HookObservedEvent` 只用于日志、trace 和 UI。

`ToolDecision` 的 REWRITE 必须携带替换参数；ASK 映射到 tool-approval interaction；
PROVIDER_POLICY 交给已配置的 provider 原生权限策略。Hook 与 SDK interaction 可组合：例如 SDK
原生 approval request 先映射到 interaction handler；
adapter 若还需要执行 OpenJiuwen 的统一工具策略，可在实际执行前调用 before-tool hook。两者不互相替代。

## Tools 与 MCP

支持两条 provider-neutral 路径：

- native SDK tool：`ToolGateway.definitions/invoke`；
- MCP：`McpServerConfig` 描述 stdio、HTTP 或 in-process server；command/url/instance 恰好一个，
  HTTP headers 与进程 env 分开表达。

Provider adapter 负责把通用结构转换成自己的 SDK options；不得把厂商配置字段加入公共模型。
动态工具执行请求属于 active SDK interaction，和 host 预先暴露的 tool gateway 是不同方向。

## Checkpoint 与恢复

`HarnessCheckpoint` 是宿主可持久化、provider 才可解释的完整信封：

- `provider` 与 provider-owned `schema_version`；
- `agent_id` 和 `host_session_id`，防止跨 agent 或跨宿主 session 恢复；
- `checkpoint_id` 幂等标识与 scope 内单调 `sequence`；
- 可选 `provider_session_id`、`revision`；
- JSON-safe `data`。

Checkpoint `data` 最大 4 MiB；超限、非有限数字或非 JSON 对象在进入 sink 前失败。

## ID 与时间作用域

- `message_id`：agent + host session 内唯一；`turn_id`：agent + host session 内唯一；
- `item_id` / `call_id`：Turn 内唯一；`request_id`：Harness start/stop cycle 内唯一；
- `checkpoint_id`：provider/agent/host session 内唯一，sequence 在同 scope 单调递增；
- event `sequence`：一个 start/stop cycle 内严格递增；
- event、deadline、started/completed timestamp 使用 UTC Unix seconds 且必须有限；
- `duration_ms` 是 monotonic clock 计算的非负 elapsed time，不由 wall clock 相减替代。

Host 在 `start` 时通过 `context.checkpoint` 提供检查点；`REQUIRE_RESUME` 缺失、provider 不匹配、
agent 不匹配或版本不可读取时必须失败。

Harness 在获得或改变可恢复 provider 状态后，通过 `context.checkpoint_sink.save(...)` 主动保存，
典型时机包括 session 激活、turn 完成、重要状态变化、定期刷新和 provider 主动通知。
相同 `checkpoint_id` 的 retry 必须返回原 receipt；不同 ID 的旧 sequence 或失败的
`expected_storage_revision` compare-and-set 必须抛 `CheckpointConflictError`，不得覆盖新状态。
`save` 返回 `CheckpointSaveReceipt` 表示宿主持久化完成。`export_checkpoint()` 保留为按需快照和停机
兜底，但不是唯一保存路径。

## 与其它 spec 的关系

- `S_18_harness-interaction-contract.md`：现有 HarnessProtocol/MemberRuntime 及 team 状态映射。
  本协议可通过 `agent_teams/external/member_runtime.py` 的 adapter 接到 MemberRuntime，不替代当前内部 seam。
- `S_05_member-spawn-and-stream.md`：成员 spawn 和 stream；本次不修改该链路。
- `S_14_monitor-and-observability.md`：events 的 telemetry 消费者可接入该观测体系。
- `S_08_team-tools-contract.md`：ToolGateway/MCP 暴露的 team tools 仍受其角色和权限约束。
