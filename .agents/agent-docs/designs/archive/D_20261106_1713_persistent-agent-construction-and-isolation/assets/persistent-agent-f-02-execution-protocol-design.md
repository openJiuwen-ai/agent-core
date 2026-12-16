---
title: Persistent Agent F_02 历史设计输入
type: reference
author: yan_zj
author_email: yanzhijun5@huawei.com
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_02_execution-protocol
---

# Persistent Agent F_02 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 构造、协议与调用隔离。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_02_execution-protocol](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_02_execution-protocol.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

## 2. 背景、目标与范围

### 2.1 为什么建立协议


这些值对象解决的是“收到的内容属于哪次调用、字段是否合法、可以如何解释”，不能替代宿主授权、日志持久化、工具副作用或渠道回执。后续同进程架构取消了执行代次、超时查询及外部窗口协议，由 F_04 收敛；本文保留原设计原因，同时明确现行接口。

### 2.2 目标与可观察行为

| 场景 | 协议要提供的结果 |
| --- | --- |
| 创建或反序列化事件 | 调用归属、事件类型、负载、时间、序号和容量可校验；错误输入被拒绝 |
| 重传同一事件 | ID、序号及完整内容保持一致；同 ID 不同内容可由纯校验识别为冲突 |
| 接收预算、群聊或知识结果 | 重新校验 DTO、匹配调用归属及适用的模型调用关联，再显式解释状态 |
| 未知用量、不完整资料或工具结果缺失 | 不推断为零用量、确定没有或未执行 |
| 构造 Agent | 必需依赖缺失或异步方法形状错误时提前失败，不调用端口验证业务可用性 |
| 提交候选回复或文件 | 表示待宿主处理的候选，不能表示已经公开、获准发送或送达 |

### 2.3 本次包含与非目标


宿主后端、生产事件队列、真正去重与持久化、授权过滤、窗口状态保存、资料内容解析、结果投递及崩溃续做不属于 F_02 的契约层验收。local_seq 的递增和原生流映射已由 F_05 实现；工具意图与完成生产者见 F_15；这些后续组件不能倒算成 F_02 当时已经实现的运行闭环。

## 4. 总体方案与设计取舍

### 4.1 方案概览

共享协议原语定义归属与不可变约束；事件按类型选择负载，结果按状态检查必要证据。后续执行组件消费这些契约，通过唯一的 record 通道交给宿主，入口流提供实时展示。下图是当前责任与调用方向，不表示 F_02 实现了全部参与方。

```mermaid
flowchart LR
    P["protocol.py<br/>归属、不可变基类、用量"] --> E["events.py<br/>AgentEvent 与类型负载"]
    P --> R["port_results.py / context.py<br/>预算、群聊与知识结果"]
    E --> C["ports.py<br/>类型化宿主协议"]
    R --> C
    C --> B["构造校验<br/>只检查依赖形状"]
    E --> X["后续执行组件<br/>EventEmitter / Rails / 入口"]
    X -->|"await record：唯一记账"| H["AgentServer<br/>队列、持久化、发送检查"]
    X -->|"AgentEvent：展示"| D["调用方持续消费"]
    H -->|"已保存候选的后续处理"| T["渠道投递与回执"]
```

协议定义不维护业务日志。图中的“发送检查”和“投递”由宿主承担；record 返回和入口 yield 各自表示什么，由分级确认规则决定。

### 4.2 关键决策


D-01～D-05 来自协议阶段的实现与审查，验证依据见第 8 节；D-03、D-04 的同进程语义及窗口后端由 F_04 更新。F_05、F_15 分别记录消费端的执行与工具行为，本文不替代其完整设计。

### 4.3 替代方案与排除理由

## 5. 详细设计：当前有效契约

本节是源码与 spec 的消费摘要。完整 Schema 和状态规则分别由 S_07、S_02、S_01、S_09 维护；旧协议的变更关系集中见第 7 节。

### 5.1 模块责任与共同归属

`InvocationRef` 以 `namespace_id / agent_id / session_id / request_id / execution_id / source_ref` 六元归属绑定事件及预算 / 资料响应。source_ref 是宿主分配的稳定请求来源；event_id 包含它。当前不存在 epoch 或 authority_handle。

`ExecutionContext` 为 frozen dataclass，另携配置指纹、版本、principal_ref、startup_scope、source_scope、policy_revision、capability_snapshot；集合归一化为 frozenset。`recovery_ref` 可选且不能等于本次 execution_id。模型本身不能证明该引用确属同 Request 的更早 Execution，关联须由宿主核查。

协议模型为 frozen、extra=forbid、validate_default=True、revalidate_instances=always。这不等于所有字段都使用严格类型：schema_version、local_seq 和 token 计数等按各自字段严格校验；完整约束以源码为准。

### 5.2 AgentEvent：稳定标识、负载和容量

- 事件含版本、六元归属、event_id、event_type、local_seq、带时区的 occurred_at、visibility、correlation_refs 和类型负载；时间归一化 UTC，排序依据 local_seq。
- schema_version 仅接受严格整数 1；local_seq 为严格正整数，作用域为单次 Execution。值对象验证序号合法性，不分配序号。
- event_id 为 `evt_` 加六元归属与 local_seq 的规范 JSON SHA-256；时间、可见范围、关联引用和负载进入完整提案摘要，不进入 ID 的归属输入。因此相同 ID 不保证内容相同，重传须复用完整原事件。
- visibility 仅为 private / progress / candidate，是建议展示范围，不授予公开权；不存在 delivered 标签或 delivered=true 终态。
- 标识最多 512 字符；文本最多 65536 字符；原因最多 4096 字符；关联 / 输出等引用最多 128 项。完整规范 JSON 的 UTF-8 字节数最多 262144（256 KiB），包含全部字段及转义开销；非法 UTF-8 被拒绝。`proposal_size()` 给出实际大小。
- 类型负载拒绝错配和额外字段。参数摘要、哈希及受控引用不应携带秘密，脱敏和引用授权不由 DTO 自动完成。

当前 11 类事件及对应负载如下；详细字段见 [S_02](../../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_02_events-and-result-handoff.md#2-数据结构与事实归属) 与 [events.py](../../../../../../openjiuwen/harness/persistent_agent/schema/events.py)。


paused 原因仅 awaiting_confirmation / stopped / budget_denied / context_unfit / error。只有 awaiting_confirmation 带 1～64 项拦截调用，tool_call_id 不重复；budget_denied、context_unfit、error 必须有 detail。这是负载校验，不是程序层面的恢复执行器。

### 5.3 宿主端口与构造检查

| 当前入口 | 作用与结果 | 责任 / 失败边界 |
| --- | --- | --- |
| `CommitPort.record(execution, event) -> None` | 唯一记账；所有调用都 await | 普通事件入队后可返回，失败记诊断；关键事件自身落盘后返回，失败停止执行；final 另检查必要候选 |
| `read_execution_log(execution, execution_id) -> tuple[AgentEvent, ...]` | 返回同 Session、同 Request 内指定执行的已保存事件，按 local_seq 排序 | 允许缺口，非空不证明完整；读取失败抛异常，空日志不证明此前未执行 |
| `BudgetPort.admit(execution, model_call_id)` | BudgetAdmission：admitted / denied | admitted 必须有 reservation_ref；denied 有原因且无 reservation_ref；失败抛异常 |
| `BudgetPort.report(execution, model_call_id, usage)` | BudgetReport：confirmed / rejected | confirmed 必须有 receipt_ref；rejected 有原因且无 receipt_ref；失败抛异常 |
| `window_backend: BaseKVStore` | 必需注入位，供内部 WindowStore 后续消费 | 只做实例类型检查，不在构造时读写；存储实现和状态格式归 S_03 |
| `GroupChatPort.recent_messages / search_messages` | 可选；返回 GroupMessagesResult | 按 ExecutionContext 的 Session 定位群，宿主授权过滤；完整群历史读取适配归 PA-23 |
| `KnowledgePort.resolve / read` | 可选；返回 MaterialReadResult | 读取获授权的精确知识版本；实际适配归 PA-13 |

`PersistentPorts.validate()` 要求 commit 的 record / read_execution_log、budget 的 admit / report 都是异步方法，window_backend 为 BaseKVStore；显式提供 group_chat、knowledge 时也检查其异步方法。当前还含 F_14 新增的可选 workspace_access，workspace_read 开启时必须提供，规则见 [S_04](../../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_04_tools-and-workspace.md)。必需依赖按当前集合判断。

形状检查不调用端口、不验证生产后端、不检查所有方法参数或返回值；缺失 / 错形状以 DEEPAGENT_CONTEXT_PARAM_ERROR 在 DeepAgent 装配前失败。普通 DTO 字段非法抛 Pydantic ValidationError；归属或模型调用错配抛 DEEPAGENT_CONTEXT_PARAM_ERROR；提案冲突抛 DEEPAGENT_INPUT_PARAM_ERROR。

### 5.4 用量、群聊和资料状态

`ModelUsage` 的 known 必须携 input_tokens 和 output_tokens 两个非负计数；unknown 必须无计数且有原因，不能伪造为零。BudgetAdmission / BudgetReport 绑定六元归属及 model_call_id，先校验再 `assert_call`；当前两者均无 unknown 状态。准入拒绝不调用模型，报告异常只记诊断，report 的 rejected 不由当前 Rail 转为暂停；具体编排见 S_01。

`GroupMessagesResult` 为 found / empty / incomplete：found 至少一条消息；empty 无消息且无 next_cursor；incomplete 必须有原因，可以带部分消息。`GroupMessage` 包括发送者、接收时间、正文、提及 / 回复 / 附件、撤回状态及 queued_request；撤回消息不能带正文，排队中的请求只作背景。完整模型见 S_09。

`MaterialSnapshot` 保留来源、范围、版本、内容引用 / 摘要、授权修订及 complete / partial 标记。`MaterialReadResult` 保留 found / empty / forbidden / partial / unavailable / unknown：empty 要求无 items、query_complete=true 且有 watermark；partial 有分页游标或不完整来源；forbidden / unavailable / unknown 必须无 items 且有原因。query_complete 与 watermark 成对。DTO 不自动校验所有业务分页一致性，也不授予正文访问权。

资料 unknown 表示查询未确定，工具 unknown 表示结果不明；二者仍有效。它们不同于已经移除的提交 / 执行权 / 控制 / 预算“跨进程结果未知”协议。

### 5.5 唯一记账、候选交接及异常路径


```mermaid
sequenceDiagram
    participant P as 后续事件生产者
    participant E as EventEmitter
    participant H as CommitPort / AgentServer
    participant V as 展示消费者
    P->>E: emit(type, payload)
    Note over E: 锁内分配 local_seq 并校验 AgentEvent
    E->>H: await record(execution, event)
    alt 普通事件成功
        H-->>E: 已接收入队
        E-->>V: 交出展示事件
    else 普通事件调用失败
        H-->>E: 异常
        Note over E: 记诊断，允许日志缺口
        E-->>V: 仍交出展示事件
    else 关键事件成功
        Note over H: 本事件落盘；final 另确认引用候选已保存
        H-->>E: 返回
        E-->>V: 交出关键事件
    else 关键事件失败
        H-->>E: 异常
        Note over E: 标记 fatal，抛运行错误，不交出该事件
    end
```

EventEmitter 的锁串行化产生、record 调用和展示顺序；宿主保存的普通日志可以缺失，不设全部前序落盘屏障。展示队列与宿主持久化队列不是同一队列；当前 emitter 的 outbox 是无界 asyncio.Queue，不能从旧架构“有界交接”推导现有背压保证。

output.proposed 始终是候选：message 必须有非空白正文且不能带 file_ref；attachment / upload / link 必须带受控 file_ref。final.output_refs 必须列出本次要交接的候选；宿主在 final 成功前保存其内容、目标和共享信息。缺失时不能删除引用后宣布完成，补交沿用原 event_id / output_id，不重跑业务任务。（2026-10-14 起由 [F_18](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_18_output-handoff.md) 替代：upload / attachment 的 file_ref 为 `sha256:<hex>` 内容摘要并带 file_path、file_size；paused 也可引用候选并享有同样保障；结束事件首次失败按原事件补交候选并重试一次。当前契约以 S_02 第 4.4 节为准。）


关键 record 失败抛运行错误，并阻止后续未开始的模型 / 工具调用；普通日志丢失不阻断关键记账。工具结果缺失或 unknown 不允许解释成“工具未执行”；续做前查证规则见 [S_05](../../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_05_confirmation-and-continuation.md) 和 [S_08](../../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_08_tool-effects-and-intent.md)。服务端须持续消费直到结束 / 异常，前端断开只结束展示订阅。业务完成、状态保存和渠道送达分别确认。

### 5.6 关键类、方法与宿主接口定义

本节补齐截至 2026-10-12 的当前定义，字段及状态约束引用第 5.1～5.4 节；模块前缀为 `openjiuwen.harness.persistent_agent`。值对象经关键字字段构造，完整字段定义、类型和默认值以链接的源码为准，不将 Pydantic 生成的 `**data` 构造器另写成手工构造签名。

| 类 / 定义来源 | 变更及可见性 | 职责、关系和关键状态 |
| --- | --- | --- |
| [schema.protocol.ProtocolModel](../../../../../../openjiuwen/harness/persistent_agent/schema/protocol.py) | 本特性新增；内部基类 | 继承 Pydantic `BaseModel`，统一 frozen、extra=forbid 及实例重校验；不持有运行句柄 |
| [schema.protocol.InvocationRef](../../../../../../openjiuwen/harness/persistent_agent/schema/protocol.py) | 新增，后由 F_04 收敛；公开 | 继承 ProtocolModel，六个必传身份字段；作为事件、预算与资料结果的共同基类 |
| [schema.events.AgentEvent](../../../../../../openjiuwen/harness/persistent_agent/schema/events.py) | 新增，后续特性调整负载；公开 | 继承 InvocationRef；schema_version=1、event_id 初始空串、visibility=private、correlation_refs=()；event_type、local_seq、occurred_at、payload 必传，校验后派生 event_id；字段含义见第 5.2 节 |
| [schema.protocol.ModelUsage](../../../../../../openjiuwen/harness/persistent_agent/schema/protocol.py) | 新增；公开 | 继承 ProtocolModel；status 必传，计数与 reason 默认 None，校验 known / unknown 的互斥形状 |
| [schema.port_results.BudgetAdmission / BudgetReport](../../../../../../openjiuwen/harness/persistent_agent/schema/port_results.py) | 新增，后由 F_04 收敛；公开 | 继承 InvocationRef；model_call_id、status 必传，reservation_ref / receipt_ref 与 reason 默认 None；验证准入或回报凭据及调用关联 |
| [schema.context.GroupMessagesResult / MaterialReadResult](../../../../../../openjiuwen/harness/persistent_agent/schema/context.py) | 新增，后续调整；公开 | 继承 InvocationRef，组合 GroupMessage / MaterialSnapshot；状态必传，消息 / 条目默认空 tuple。完整查询、消息和快照定义同文件，语义见第 5.4 节 |
| [ports.PersistentPorts](../../../../../../openjiuwen/harness/persistent_agent/ports.py) | 新增，后由 F_04 / F_14 调整；公开 | frozen、kw_only dataclass；六个依赖成员默认 None，类型及必需性见第 5.3 节；宿主注入后供构造和执行共同消费 |

这些 DTO 不创建模型、连接或持久化记录，也没有异步释放方法；frozen 约束不代替宿主授权。事件负载类、字段上限和 event_type 映射由第 5.2 节及 events.py 维护。

| 关键同步方法 / 完整源码签名 | 输入输出与调用条件 | 异常及副作用 |
| --- | --- | --- |
| `InvocationRef.from_execution(cls, execution: ExecutionContext) -> InvocationRef`（classmethod） | 复制六元归属为协议值对象，不复制配置及授权快照 | 非 ExecutionContext 为 CONTEXT_PARAM_ERROR，字段错误为 ValidationError；不改 execution |
| `InvocationRef.assert_matches(self, execution: ExecutionContext) -> None` | 消费宿主响应前比对六元身份 | 错配为 CONTEXT_PARAM_ERROR；无存储副作用 |
| `AgentEvent.create(cls, execution: ExecutionContext, **fields) -> AgentEvent`（classmethod） | fields 提供 event_type、local_seq、occurred_at、payload 及可选字段；调用方分配序号 | Schema 错误为 ValidationError；只创建提案，不记账 |
| `AgentEvent.proposal_size(self) -> int` / `proposal_digest(self) -> str` | 返回规范 JSON 的 UTF-8 字节数 / SHA-256 | 无持久化副作用；大小不是仅正文长度 |
| `AgentEvent.assert_same_proposal(self, other: AgentEvent) -> None` | 校验同 event_id 且完整提案摘要相同，用于重传比较 | 不同类型、ID 或正文为 INPUT_PARAM_ERROR；不实现去重存储 |
| `BudgetAdmission.assert_call(self, execution: ExecutionContext, model_call_id: str) -> None` / `BudgetReport.assert_call(self, execution: ExecutionContext, model_call_id: str) -> None` | DTO 校验后比对身份与模型调用 ID | 错配为 CONTEXT_PARAM_ERROR，不申请或扣减额度 |
| `PersistentPorts.validate(self) -> None` | 构造前核对异步方法存在及 BaseKVStore 类型 | 缺必需依赖、方法形状错误为 CONTEXT_PARAM_ERROR；不调用宿主 |

本特性没有独立运行函数：上述创建、比较均属于类方法。序号分配、唯一 record 调用、队列及错误编排由后续 [F_05](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_05_execution-entries.md) 的 EventEmitter 实现，不能由 DTO 方法推导执行能力。

宿主接口均为 [ports.py](../../../../../../openjiuwen/harness/persistent_agent/ports.py) 中的 `Protocol`，实现方是 AgentServer / 宿主适配器，通过 `PersistentPorts(...)` 注入；不要求实现类继承 Protocol，不由本包自动创建生产后端。CommitPort、BudgetPort 未在外层导出，GroupChatPort、KnowledgePort 已导出。下表是带参数类型、默认值及返回类型的完整方法定义，全部为异步方法。

| 接口方法 | 调用方、完成条件及失败语义 |
| --- | --- |
| `CommitPort.record(self, execution: ExecutionContext, event: AgentEvent) -> None` | EventEmitter 顺序 await；普通入队 / 关键落盘 / final 候选确认见第 5.5 节。宿主按 event_id 去重，并核对同 ID 的完整提案；抛异常不表示外部一定未写入 |
| `CommitPort.read_execution_log(self, execution: ExecutionContext, execution_id: str) -> tuple[AgentEvent, ...]` | 后续日志整理 / 续做读取同 Session、Request 的目标 Execution；按 local_seq 排序且可有缺口，失败抛异常；当前 DTO 层不消费日志 |
| `BudgetPort.admit(self, execution: ExecutionContext, model_call_id: str) -> BudgetAdmission` | 模型调用前申请；返回 admitted / denied，调用异常由消费方处理；同 ID 预留的重试 / 对账责任由宿主实现 |
| `BudgetPort.report(self, execution: ExecutionContext, model_call_id: str, usage: ModelUsage) -> BudgetReport` | 模型调用后回报 known / unknown 用量，返回 confirmed / rejected；回报失败不允许重跑模型来补凭据 |
| `GroupChatPort.recent_messages(self, execution: ExecutionContext, cursor: str \| None = None, limit: int = 20) -> GroupMessagesResult` | 宿主按 Session 解析群及授权，返回游标后的最近页；参与判断实际传 limit=8，见 F_07；DTO 层不验证宿主是否遵守 limit |
| `GroupChatPort.search_messages(self, execution: ExecutionContext, query: GroupMessageQuery) -> GroupMessagesResult` | 消费有界查询，筛选条件与默认 limit=50 见 context.py；F_07 不调用搜索 |
| `KnowledgePort.resolve(self, execution: ExecutionContext, query: MaterialQuery) -> MaterialReadResult` | 解析授权范围内的资料引用和版本；空、部分及未知须按第 5.4 节区分，不返回默认成功 |
| `KnowledgePort.read(self, execution: ExecutionContext, material_ref: str, version_ref: str) -> MaterialReadResult` | 读取指定资料的精确获授权版本；引用不授予访问权，实际消费适配由 PA-13 接入 |

WorkspaceAccessPort 的完整定义及调用约束见 [F_14 第 5.7 节](../../D_20261106_1713_persistent-agent-workspace-and-tool-effects/assets/persistent-agent-f-14-workspace-file-read-design.md#57-关键类函数与工具接口定义)。window_backend 使用既有 BaseKVStore，不新增 Protocol；这些接口未定义统一超时、取消回滚或跨调用自动重试，相关能力必须由宿主及各消费特性明确实现和验证。

## 6. 影响面与实施设计

| 位置 | 作用与阶段归属 |
| --- | --- |
| [schema/protocol.py](../../../../../../openjiuwen/harness/persistent_agent/schema/protocol.py) | F_02 引入共同原语；F_04 收敛归属 |
| [schema/execution.py](../../../../../../openjiuwen/harness/persistent_agent/schema/execution.py) | 宿主不可变执行快照；F_04 删除租约字段，保留 recovery_ref |
| [schema/events.py](../../../../../../openjiuwen/harness/persistent_agent/schema/events.py) | F_02 稳定事件 / 负载 / 容量；F_04 收敛当前 11 类事件 |
| [schema/port_results.py](../../../../../../openjiuwen/harness/persistent_agent/schema/port_results.py) | 原多端口结果收敛为预算响应 |
| [schema/context.py](../../../../../../openjiuwen/harness/persistent_agent/schema/context.py) | 知识 Material 模型保留，旧窗口 DTO 删除，新增群消息模型 |
| [ports.py](../../../../../../openjiuwen/harness/persistent_agent/ports.py)、[build_context.py](../../../../../../openjiuwen/harness/persistent_agent/schema/build_context.py) | 类型化协议、必需 / 可选注入与构造前检查 |
| [外层 __init__.py](../../../../../../openjiuwen/harness/persistent_agent/__init__.py) | 继续懒导出协议值对象；CommitPort / BudgetPort 协议从内部 ports.py 取用，不据名称推定为外层导出 |
| [emitter.py](../../../../../../openjiuwen/harness/persistent_agent/execution/emitter.py)、[model_rail.py](../../../../../../openjiuwen/harness/persistent_agent/execution/model_rail.py) | F_05 后续提供序号、记账、预算消费；非 F_02 原交付 |
| [tool_intent_rail.py](../../../../../../openjiuwen/harness/persistent_agent/execution/tool_intent_rail.py) | F_15 后续提供写意图及工具结果；真实关键持久化由宿主实现 |

原实施顺序是先写协议测试确认失败，再实现 protocol / events / port_results、更新 ports 和导出，补边界回归，定向验证及独立审查，最后同步 S_01 / S_02 和计划。来源、窗口及版本化资料契约在 2026-09-29 补齐。events 与 port_results 共用 InvocationRef / ModelUsage，ports 消费二者，事件模型不反向导入 ports，避免循环依赖。

本次仅修改 F_02：既有 spec 已给出当前定义，未改变接口或架构，不新增 spec、特性条目、排期或完成数。当前契约调整证据继续由 F_04 提供；原计划 PA-01 的 authority handle 等证据按原交付理解，其当前替代由 PA-04 承接，不能拿旧源码行号判断现行字段。

## 7. 兼容与迁移

F_04 记录旧事件未在生产环境落盘，无需兼容旧持久数据，因此事件 schema_version 仍为 1。这不表示旧接口仍可用：旧字段、事件和导出被明确拒绝，不能原样反序列化成新模型或伪装成当前契约。未来生产持久数据变化须另行评估版本与迁移，不能沿用这一历史前提。

### 8.1 独立验证入口与验收对应

独立协议测试无需真实模型、数据库、飞书或生产宿主。构造测试使用异步端口替身、真实 Spec / Session 及窗口后端替身；它只能证明装配和形状检查。完整验收定义和当前状态归统一开发计划 PA-01 / PA-04，本文不另建同义验收 ID；以下按现有测试函数定位技术证据。

| 验证范围 / 预期 | 已有入口与关键检查 |
| --- | --- |
| 来源与归属可校验，旧租约字段拒绝，恢复引用不指向自己 | [test_protocol.py](../../../../../../tests/unit_tests/harness/persistent_agent/test_protocol.py)：test_request_source_is_required_and_bound_to_protocol_identity、test_execution_context_has_no_lease_fields、test_recovery_ref_names_an_earlier_execution |
| JSON 往返保留事件，完整重传一致，内容改变冲突；隔离不同归属 | 同文件：test_event_roundtrip_keeps_id_payload_and_digest、test_retransmission_is_same_proposal_but_changed_content_conflicts、test_event_ids_separate_execution_scope |
| 类型负载、版本、UTC、不可变、UTF-8 与容量边界；空白片段无损 | 同文件：test_malformed_event_rejected、test_event_and_nested_payload_are_immutable、test_invalid_envelope_version_or_id_is_rejected、test_equivalent_timezones_have_identical_proposal_digest、test_reply_delta_preserves_whitespace_chunks 及容量用例 |
| 11 类事件、五种暂停原因、工具摘要和删除导出符合当前协议 | 同文件：test_event_types_removed_by_v2_are_rejected、test_pause_payload_rules、test_all_tool_outcomes_reject_empty_summaries_even_with_references、test_contracts_removed_by_v2_are_not_exported |
| 预算凭证及模型调用匹配，unknown 用量不为零，资料未确定不为空 | 同文件：test_budget_receipts_bind_model_call_and_require_reservation、test_unknown_usage_is_not_zero、test_knowledge_material_keeps_unknown_distinct_from_empty |
| 群结果区分 found / empty / incomplete，撤回不带正文，查询边界合法 | 同文件：test_group_results_distinguish_found_empty_and_incomplete、test_group_message_hides_recalled_text_and_normalizes_time、test_group_search_requires_a_criterion_and_ordered_range |
| 构造前拒绝必需依赖缺失 / 错形状，合法可选端口接受；不调用业务 | [test_construction.py](../../../../../../tests/unit_tests/harness/persistent_agent/test_construction.py)：test_missing_required_dependency_fails_before_deep_agent_build、test_injected_dependencies_must_satisfy_their_contract_before_build、test_factory_returns_native_deep_agent_without_side_effects |
| 后续消费者按序记账、容量试探不占号、普通失败继续、关键失败停止 | [test_emitter.py](../../../../../../tests/unit_tests/harness/persistent_agent/test_emitter.py)、[test_entries.py](../../../../../../tests/unit_tests/harness/persistent_agent/test_entries.py)；完整运行记录见 F_05 |
| 写意图先记账、工具结果关联及失败关闭 | [test_tool_intent_rail.py](../../../../../../tests/unit_tests/harness/persistent_agent/test_tool_intent_rail.py)；组件与跨仓边界见 F_15 |

