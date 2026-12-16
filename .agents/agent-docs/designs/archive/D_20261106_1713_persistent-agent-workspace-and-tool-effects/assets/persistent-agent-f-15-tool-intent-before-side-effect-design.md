---
title: Persistent Agent F_15 历史设计输入
type: reference
author: yan_zj
author_email: yanzhijun5@huawei.com
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_15_tool-intent-before-side-effect
---

# Persistent Agent F_15 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 工作空间访问与工具副作用。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_15_tool-intent-before-side-effect](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_15_tool-intent-before-side-effect.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

## 2. 特性方案与验收要求

### 2.1 核心决策与成立条件

| 决策 | 选择及依据 | 代价与成立条件 |
| --- | --- | --- |
| D-01 默认写、精确名称白名单 | 当前 ToolCard 有 `idempotent`，没有只读 / 副作用字段。agent-core 内部显式登记只读名称，名单外一律先记意图 | 依赖 Harness 当前按模型可见工具名唯一解析能力的注册语义；不检查实现类，同名替换须遵守只读约定 |
| D-02 Persistent 统一装配 | Spec 构造统一挂载意图 Rail，不增加 ToolCard 字段、Spec 开关或宿主分类端口 | 普通 DeepAgent 不安装该 Rail；低层无 emitter 的写调用失败关闭 |
| D-03 复用唯一事件通道 | 复用 ToolIntentPayload、ToolCompletedPayload、EventEmitter 和 CommitPort，不另建日志或确认通道 | agent-core 只能等待端口返回；真正的落盘保证由宿主兑现并验证 |
| D-04 调用内状态与稳定操作关联 | 每个回调上下文独立保存状态；operation_id 不含 execution_id，便于同 Request 跨执行关联 | 调用内去重不等于跨 Execution 的持久化去重；新的工具调用 ID 是新的操作 |
| D-05 意图关键、结果普通 | 意图失败阻止写工具；完成事件失败只诊断；无法确认的写异常按 unknown | 完成日志允许缺失，继续时必须查证源状态；结果事件不作为后续步骤的可靠提交屏障 |
| D-06 重试仍依赖显式幂等 | 仅保留原生 Resilience Rail 对显式 `ToolCard.idempotent=True` 工具的重试请求 | 白名单不声明幂等，Persistent 不新增自动重试、查询、取消或补偿 |

D-01 的名称约定和 D-03 的宿主可靠确认是方案成立的重要前提。若模型可见名称允许指向不同副作用能力，须重新评估分类；若宿主仅入内存队列就返回，须先补齐关键事件确认，不能宣称可靠意图记账。

### 2.2 分类及低层入口

[effect_policy.py](../../../../../../openjiuwen/harness/persistent_agent/tools/effect_policy.py) 是唯一分类来源：

```python
READ_ONLY_TOOL_ALLOWLIST = frozenset({"read_file", "list_files", "share_file", "read_execution_record"})

def is_read_only_tool_name(tool_name: str | None) -> bool:
    return tool_name in READ_ONLY_TOOL_ALLOWLIST
```


PA-18 加入 `read_execution_record`：它只读取当前 Session、当前 Request、本次续做已核验执行链的日志快照（续做开始时读取一次，按事件分页，不再每次重新读取），新任务调用返回不可用。该工具不改变办公空间或外部系统，因此免写意图，实际派发后仍按普通只读工具记完成事件。工具的声明条件、查询范围与分页契约由 [F_20](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md) D-08 唯一维护；本次不改变白名单名称、PA-15 负责人或其宿主可靠确认责任。

只读取 Harness 实际暴露给模型、进入 `ToolCallInputs.tool_name` 的完整名称。不折叠大小写，不猜别名，不匹配前后缀或 `read` / `search` 关键词，也不核验 AbilityManager 当前绑定的实例或实现类。

| 条件 | 当前处理 |
| --- | --- |
| 身份和参数有效，名称精确为 read_file / list_files / share_file / read_execution_record | 不产生 tool.intent；派发后有 emitter 时产生 tool.completed，operation_id 为 None |
| 已注册但名单外，或未知、自定义、MCP、宿主新增名称 | 按有副作用处理，必须等待写意图确认后才允许底层派发；此分类不证明工具已注册或一定可执行 |
| 工具调用 ID / 名称缺失、非字符串、空值或含空白 | 只读和写调用均失败关闭，不因命中白名单豁免身份检查 |
| 参数无法规范化或摘要生成失败 | 只读和写调用均失败关闭，不放行底层工具 |
| 无正式 emitter | 身份 / 参数有效的白名单调用可执行，但无持久事件；写调用失败关闭 |

只有经过审查、确认不改变外部状态的能力才可加入白名单。PA-12、PA-23 等新增只读工具时，由对应特性登记确切暴露名称；登记前仍按写处理。JiuwenSwarm 不维护第二份运行时名单。白名单既不授予办公空间访问权，也不能保证宿主将任意同名自定义工具替换为只读实现。

### 2.3 组件与接入位置

以下链接中的 `persistent_agent/` 指外层包下的实际实现子包。

| 组件 / 关键符号 | 责任与本次关系 |
| --- | --- |
| [effect_policy.py](../../../../../../openjiuwen/harness/persistent_agent/tools/effect_policy.py) | 内部名称分类函数和常量，不扩展外层公共 API |
| [PersistentToolIntentRail](../../../../../../openjiuwen/harness/persistent_agent/execution/tool_intent_rail.py) | 继承 DeepAgentRail；构造参数为 `binding: ConstructionBinding`；before_tool_call、on_tool_exception、after_tool_call 均为异步回调 |
| [PersistentAgentSpec.resolve_parts](../../../../../../openjiuwen/harness/persistent_agent/schema/spec.py) | 统一追加意图 Rail，传入实际类型为 ConstructionBinding 的 `context.binding`；通过绑定取得当前 ExecutionContext 和 ExecutionControl |
| [ConstructionBinding](../../../../../../openjiuwen/harness/persistent_agent/schema/build_context.py)、[ExecutionControl](../../../../../../openjiuwen/harness/persistent_agent/execution/control.py) | 构造上下文持有调用级控制；control 保存 emitter、首个 fatal 和停止 / 取消原因 |
| [EventEmitter.emit](../../../../../../openjiuwen/harness/persistent_agent/execution/emitter.py) | `async def emit(self, event_type: EventType, payload: Any) -> AgentEvent`；锁内创建和顺序记账，再交给展示队列 |
| [CommitPort.record](../../../../../../openjiuwen/harness/persistent_agent/ports.py) | `async def record(self, execution: ExecutionContext, event: AgentEvent) -> None`；宿主实现，不新增 PA-15 专用端口 |
| [entries.py](../../../../../../openjiuwen/harness/persistent_agent/execution/entries.py)、[model_rail.py](../../../../../../openjiuwen/harness/persistent_agent/execution/model_rail.py) | 正式入口安装 emitter、保留并重新抛出 fatal，控制后续模型及工具调用 |
| [ToolCallResilienceRail](../../../../../../openjiuwen/harness/rails/tool_call_resilience_rail.py) | 复用共享原生重试；Persistent 在其异常回调之后约束重试，不修改个人版行为 |

Rail 实例只持有 binding。`ctx.extra["_persistent_tool_intent_state"]` 保存本调用的 ID、工具名、参数哈希、摘要、operation_id、dispatched 和 completed；不在 Rail 上建立所有工具共用的可变字典。新 Execution 的新实例不会自动恢复该字典。

#### 2.3.1 关键类、函数与回调接口定义

本节按 2026-10-12 当前实现补充。实现模块前缀为 `openjiuwen.harness.persistent_agent`；本特性新增内部策略和 Rail，复用已公开的事件 DTO，不新增宿主 Protocol 或外层入口。

核心类 [execution.tool_intent_rail.PersistentToolIntentRail](../../../../../../openjiuwen/harness/persistent_agent/execution/tool_intent_rail.py) 继承 `DeepAgentRail`，构造签名为 `__init__(self, binding: ConstructionBinding)`（源码未标返回类型），由 PersistentAgentSpec.resolve_parts 创建并追加到 parts.rails。实例只持有 `_binding`，作用域为一次构造；依赖通过 binding.execution / control 间接取得，不拥有宿主连接或关闭宿主端口。priority=5，AFTER_TOOL_CALL 回调优先级单独提高，具体顺序见第 2.4 节。

| 关键成员 / 初始值 | 创建与更新主体 | 约束与作用 |
| --- | --- | --- |
| `_binding: ConstructionBinding` | Rail 构造器设定，不重绑 | 取固定 Execution、emitter、fatal 和 abort_reason；完整绑定类见 F_01 |
| `ctx.extra["_persistent_tool_intent_state"]` | 首次成功通过屏障时建立，同回调上下文重试复用 | dict 保存 tool_call_id、tool_name、params_digest、args_summary、operation_id、dispatched、completed；completed 初始 False，尝试最终完成事件前置 True；不是 Rail 属性或持久操作索引 |

| 核心方法 / 完整源码签名 | 输入、返回值与调用条件 | 异常及副作用 |
| --- | --- | --- |
| `callback_priority(self, event: AgentCallbackEvent) -> int`（同步） | 返回 AFTER_TOOL_CALL 的 1,000,005 或其他事件的 5 | 无事件 / 资源副作用，用于原生选择注册回调顺序 |
| `async before_tool_call(self, ctx: AgentCallbackContext) -> None` | 权限 / 确认及停止守卫之后消费 ToolCallInputs；校验身份与参数，白名单直接设状态，其余 await tool.intent 后再次检查控制 | 失败标 fatal、request_force_finish 并可能抛运行错误；只有通过屏障才允许底层派发；本方法自身不调用工具 |
| `async on_tool_exception(self, ctx: AgentCallbackContext) -> None` | 共享重试 Rail 提出请求后检查实际 ToolCard.idempotent | fatal 或非显式 True 时 consume_retry_request；不重新记账或自行发起工具重试 |
| `async after_tool_call(self, ctx: AgentCallbackContext) -> None` | 原始最终结果 / 异常、已 dispatched、未 completed 且有 emitter 时处理 | 先置 completed，再尝试一次普通 tool.completed；摘要或事件失败只诊断，不覆盖原结果；未派发不伪造完成 |
| `_operation_id(self, tool_call_id: str) -> str`（同步） | 返回五项身份的 `op_` SHA-256；不含 execution_id / source_ref | 无外部副作用；跨 Execution 相同值不等于禁止重复写入 |
| `_params_digest(arguments: Any) -> str`（staticmethod） | JSON 字符串先解码，None 作空对象，生成规范 JSON 哈希 | 不可序列化、NaN 或 UTF-8 错误可抛异常，before_tool_call 转 fatal；不在事件保存原始参数 |
| `_args_summary(cls, arguments: Any) -> str` / `_result_summary(cls, result: Any, exception: BaseException \| None) -> str`（classmethod） | 返回最多 500 字符脱敏摘要；坏参数 JSON、原始文本 / 异常结果使用省略说明 | 无存储副作用；过滤范围见第 2.5～2.7 节，不承诺任意嵌套容器或正文脱敏 |

上述方法完整定义来自 tool_intent_rail.py；方法的类名限定和调用方向见第 2.3 节，不把内部辅助方法导出为 API。ToolIntentPayload / ToolCompletedPayload 的字段、必填项、默认值与关联规则引用第 2.5 / 2.7 节及 [events.py](../../../../../../openjiuwen/harness/persistent_agent/schema/events.py)，两类继承 ProtocolModel，字段构造 / 校验本身不代表写操作已经发生。

| 独立函数 / 完整签名 | 变更与调用方 | 输入输出、异常及副作用 |
| --- | --- | --- |
| [tools.effect_policy.is_read_only_tool_name](../../../../../../openjiuwen/harness/persistent_agent/tools/effect_policy.py)：`is_read_only_tool_name(tool_name: str \| None) -> bool`（同步） | 本特性新增内部函数，before_tool_call 消费；定义已在第 2.2 节给出 | 精确白名单成员判断，无外部副作用，不授予路径权限或校验实现类 |
| [execution.entries.redact_arguments](../../../../../../openjiuwen/harness/persistent_agent/execution/entries.py)：`redact_arguments(arguments: Any) -> str`（同步） | 复用内部函数，参数 / 结果摘要及确认卡片消费 | 返回最多 TEXT_MAX_CHARS 字符的 JSON / 文本；dict / list 敏感键值替为 `***`，坏 JSON 原串在此函数中仅 strip / 截断，Rail 另用省略策略。未知对象 default=str，递归结构等异常由调用方处理 |

扩展接口是原生 Rail 回调：完整 AgentCallbackContext / AgentCallbackEvent 定义见[原生回调基类](../../../../../../openjiuwen/core/single_agent/rail/base.py)，DeepAgentRail 定义见[Harness Rail 基类](../../../../../../openjiuwen/harness/rails/base.py)。原生框架注入 ctx.inputs、ctx.extra、ctx.exception、ctx.agent 和停止 / 重试控制方法；Rail 经 parts.rails 装配并由原生首次初始化注册，调用方不直接把任意 dict 当回调上下文。before 与 exception / after 的优先级语义见第 2.4 / 2.8 节，取消或框架跳过收尾时不保证 after 一定发生。

持久化接口复用 `EventEmitter.emit` 与 `CommitPort.record`，完整签名分别由 [F_05 第 2.3.1 节](../../D_20261106_1713_persistent-agent-execution-and-confirmation/assets/persistent-agent-f-05-execution-entries-design.md#231-关键运行类函数与扩展接口定义) 和 [F_02 第 5.6 节](../../D_20261106_1713_persistent-agent-construction-and-isolation/assets/persistent-agent-f-02-execution-protocol-design.md#56-关键类方法与宿主接口定义)维护。宿主必须在 tool.intent 自身可靠保存后返回；普通 tool.completed 的返回不证明落盘。Rail 没有自定义超时、取消补偿或跨 Execution 去重接口，未知结果查证归后续续做能力。

### 2.4 授权、记账与派发顺序

回调 priority 越大越先运行。意图 Rail 默认 priority 为 5，before_tool_call 位于权限 / 中断 Rail 和 PersistentModelCallRail（priority 10）的停止检查之后；after_tool_call 单独使用 1,000,005，以便在工具结果转换前读取原始结果。它是既有保护链末端的写前屏障；新增更晚改参或改变派发决定的 Rail 时须重新核对顺序，不能仅靠“最后一道”表述保证任意扩展组合安全。

```mermaid
flowchart TD
    A["原生工具调用"] --> B["权限 / 确认与停止检查"]
    B --> C{"仍允许进入工具执行路径？"}
    C -->|否| X["不记意图，不记完成"]
    C -->|是| D["校验调用身份，规范化参数"]
    D --> E{"精确命中只读名单？"}
    E -->|是| F["设置本调用 dispatch 标记"]
    E -->|否| G["await tool.intent → CommitPort 可靠确认"]
    G -->|失败| H["保留 fatal，force-finish，入口抛异常"]
    G -->|成功| I{"记账等待后仍可派发？"}
    I -->|否| J["不派发；已保存意图可能仍未决"]
    I -->|是| F
    F --> K["底层工具；仅显式幂等可保留原生重试"]
    K --> L["最终返回 / 最终异常时，尝试一次普通 tool.completed"]
```

权限等待、拒绝、force-finish、fatal、停止 / 取消或原生 skip 标记已经阻止调用时，不提前登记“即将执行”的意图。`_skip_tool` 和按调用 ID 的 `_skip_tool_calls` 都在屏障检查范围内。确认同意后若原生恢复实际派发被拦截工具，仍须走同一写前屏障；正常确认恢复与崩溃续做不是同一条路径。

dispatch 标记表示通过屏障、允许派发，不是外部写入成功的事实。只有名称 / 参数校验通过且只读，或写意图记录成功并完成停止复核后，才设置它。没有标记的 after_tool_call 不产生完成事件。

### 2.5 操作身份、参数和调用内去重

`tool.intent` 沿用既有 [ToolIntentPayload](../../../../../../openjiuwen/harness/persistent_agent/schema/events.py)，字段处理如下：

| 字段 | 当前生成规则与限制 |
| --- | --- |
| tool_call_id / tool_name | 原生调用 ID 和模型可见工具名；必须为非空且不含空白的字符串 |
| operation_id | `op_` 加 namespace_id、agent_id、session_id、request_id、tool_call_id 五项身份的规范 JSON SHA-256；不含 execution_id，也不含 source_ref |
| params_digest | 参数规范 JSON 的 SHA-256：字符串先尝试 JSON 解码；排序键、紧凑分隔、UTF-8、不允许 NaN；None 按空对象。非法 JSON 字符串仍以原字符串参与哈希 |
| target_ref | 仅接受显式参数 target_ref：非空、不含空白、最长 512 字符的字符串；其他情况为 None，不从 file_path、path、正文或名称推断目标 |
| args_summary | JSON 参数复用 entries.redact_arguments，最多 500 字符；非法 JSON 字符串用固定省略说明，不把原串写入摘要 |

同一回调上下文重入时，核对 tool_call_id、工具名和 params_digest 全部一致，再复用 operation_id 和已登记意图；名称、ID 或参数变化会标记 fatal 并阻止执行，不静默当作重试。JSON 对象键顺序变化不改变哈希；新的工具调用 ID 表示新操作。

**去重的作用域是同一调用上下文。** 相同身份跨 Execution 可生成相同 operation_id，但新上下文会再次产生意图事件；不同 Execution 的 event_id 也不同。当前 Rail 没有持久化操作索引，不主动查询历史意图或已完成结果。稳定关联不等于跨 Execution 禁止重复派发，更不是外部系统的幂等键保证；跨进程继续须由 PA-17、PA-18 查证。

参数与结构化结果摘要按字典键名过滤：不区分大小写，键名含 password、secret、token、key、credential、authorization 时将值替换为 `***`，递归处理字典和列表。参数哈希不能还原调用参数，脱敏摘要也不能用作精确重放正文。这套过滤不保证检测任意正文、未知对象或所有嵌套容器内的秘密。

### 2.6 关键失败与并行边界

写调用必须 `await emitter.emit(TOOL_INTENT, ...)`；只有宿主 `record` 成功返回才继续。record 的关键失败由 emitter 保存 `DEEPAGENT_RUNTIME_ERROR` 到首个 fatal 并抛出。事件构造等其他异常若尚未设置 fatal，由 Rail 补记关键运行错误。

原生 before_tool_call 框架可能捕获回调异常，单纯抛异常不足以阻止包裹的工具方法；因此 Rail 同时 request_force_finish。入口发现 fatal 后重新抛出，后续模型 / 工具也受控制 Rail 阻止；不能把该错误降为普通工具失败或 `execution.paused(error)`。force-finish 载荷中的 `persistent_pause / error` 是内部停止信号，不等于已经提交正式暂停事件。

同一 Execution 的事件使用 emitter 锁顺序记账，允许 local_seq 缺口。前序普通日志失败不阻止本条关键意图确认，也不要求所有普通事件都先落盘。意图等待结束后复核 fatal、abort_reason 和 force-finish，防止等待锁的兄弟调用在另一调用失败 / 停止后继续派发。

这项复核可能留下“意图已保存但实际未派发”的记录；不得将它直接判定为成功或未执行。屏障也不能撤回已经派发的外部请求；已在途的其他工具可能已产生效果，取消、补偿和继续查证仍按 S_05 处理。

### 2.7 最终完成事件与摘要

只在有调用状态、已通过 dispatch、尚未 completed 且有 emitter 时，after_tool_call 尝试提交一次 `tool.completed`。只读 operation_id 为 None，写调用关联前序意图。ToolCompletedPayload 沿用 tool_call_id、tool_name、args_summary、status、result_summary、operation_id、reason 和可选 result_refs；**当前 Rail 未填充 result_refs，采用默认空元组**。


显式失败只读取原始字典 / 对象的 success 标记；JSON 字符串即使包含 `success: false`，也不会为状态判定自动解码。工具适配器应返回符合契约的结构化结果。不能把“任意失败文本”或“函数没有抛异常”扩展解释为完整业务结论。


completed 标记在提交前设置，避免同一上下文重复收尾；普通事件构造或 record 失败只诊断，不替换原生结果，也不自动补发完成事件。record 失败后 emitter 仍可能向展示队列交出事件，因此流中看到 tool.completed 不证明它已保存。后续步骤不等待“完成回执落盘”才能继续。


### 2.8 与原生幂等重试的衔接

`ToolCard.idempotent` 只声明可安全重复调用，不用于只读 / 写分类。Shared ToolCallResilienceRail（priority 70）先提出重试请求，本 Rail（priority 5）的 on_tool_exception 随后检查 AbilityManager 中的实际 ToolCard：只有 `idempotent is True` 且无 fatal 才保留请求；默认 False、缺失 ToolCard、非 ToolCard 能力或 fatal 均清除请求。

这是 Persistent 侧的收紧，不改共享 Resilience Rail 对普通 DeepAgent 的既有行为。显式幂等只是允许保留已提出的请求，不保证所有异常都必然重试；重试类型、次数和退避仍由原生策略决定。同一原生重试复用上下文，仍校验身份 / 参数哈希，不重复记意图，只记录最终完成结果。

PA-15 不主动重试未知写结果，不要求外部系统提供幂等键、查询、取消或补偿接口。外部超时虽可在明确幂等的条件下安全重试，仍不能被自动解释为“上次没有执行”。

### 2.9 拒绝的方案及契约影响


不修改 ToolCard、AgentEvent、ToolIntentPayload、ToolCompletedPayload、PersistentPorts 或 ExecutionContext 公共字段；不增加 Spec 副作用开关和公共导出。关键 / 普通事件等级沿用现行架构 §6.2 和 S_02，而非旧章节编号。新增的内部策略和 Rail 只影响 Persistent 的工具调用；只读完成事件、写操作关联及显式幂等约束以 S_08 为准。

### 2.10 验收场景与证据入口

下表展开总计划 PA-15 的既有行为边界，使用 PA-15-V-* 定位预期；测试实际通过、失败和未执行统一见第 4 节。无独立前端页面，不为本能力新建页面或把模拟确认算作产品验收。


来源映射：架构 §6.2、§8.2 及 S_08 I-1～I-5 → V-01～V-08；S_02 I-1 / I-2 / I-4 → V-03、V-06、V-08。PA-14-V-07 的事件子范围引用本文，不另复制一套验收。

架构 §12.2.1 验证点 5（工具中途停止）和 7（确认恢复后崩溃）是共享场景：PA-15 提供意图 / 结果事实，PA-09 / PA-18 及窗口特性承担控制、旧现场整理和继续查证；主责与结论仍按总计划对应行维护。PA-15 的 V-04 / V-08 只是其中输入侧子范围，不能凭组件通过关闭完整验证点或 M2c。

## 3. 依赖、并行开发与联合交付

### 3.1 最小硬前置与独立验证条件

**PA-15 的开工硬前置仍为 PA-04**：需要收敛后的 ToolIntentPayload / ToolCompletedPayload、CommitPort、ExecutionContext 归属及关键 / 普通事件契约。当前执行入口和 emitter 已提供组件接缝，可用测试替身独立验证屏障，不重新实现推理循环。

PA-14 不是 PA-15 的硬前置：两个白名单名称由该能力提供，但分类、意图及失败测试可用同名只读替身和名单外写替身完成。PA-15 不要求先实现 PA-14 的办公空间授权适配；也不把 PA-09、PA-10、PA-16 或 PA-18 的完整实现全部列为开工条件。

独立验证采用真实 DeepAgent / 原生工具回调和本地模型，CommitPort、预算、会话状态、窗口组装与确认转换可用遵守同一契约的测试替身。正式生产 execute 仍受 PA-06 / PA-10 接入门禁约束，resume 受 PA-09 / PA-10 门禁约束，recovery_ref 续做当前拒绝；不能用替身测试证明这些生产入口已全面开放。

### 3.2 依赖及交付关系

以下为 **PA-15 局部辅助视图**：细实线是开工硬前置，虚线是联合验收；省略全局其他特性和 M1 的内部依赖，完整关系及 M1 后交付顺序以统一开发计划为准。M2b / M2c 节点只表示 PA-15 参与的子范围，不表示图中参与方已齐全。

```mermaid
flowchart LR
    P04["PA-04 契约基础"] -->|事件与端口契约| P15["PA-15 写前意图屏障"]
    P14["PA-14 授权读取"] -->|授权和文件工具基础| P16["PA-16 文件修改"]
    P15 -->|写前可靠记账能力| P16
    P14 -.->|授权读取| M2B{"M2b 办公空间读写"}
    P15 -.->|写前屏障| M2B
    P16 -.->|受控修改| M2B
    P15 -.->|未决意图事实| M2C{"M2c 崩溃后续做"}
    P17["PA-17 日志整理"] -.->|读取不完整日志| M2C
    P18["PA-18 继续查证"] -.->|查证后继续| M2C
    HOST["外部：AgentServer 真实 CommitPort / 存储"] -.->|可靠确认联调| M2B
    HOST -.->|退出后意图可读| M2C
```

PA-14、PA-15 和宿主端口可以按契约并行推进。PA-16 需要 PA-14 的授权读取和 PA-15 的意图记账都达到相应范围后才能开放。PA-17 / PA-18 可以准备日志整理与查证规则，最终在 M2c 联合验证未决写操作；这不是 PA-15 等待整个恢复特性才能开发。


### 3.3 JiuwenSwarm / AgentServer 适配责任

白名单分类不要求 JiuwenSwarm 增加适配器或副作用表。未登记的宿主只读工具仍按写处理，安全代价是多一条意图；如果需免记账，应先在 agent-core 审查登记名称。

完整保证要求宿主兑现既有 `PersistentPorts.commit.record(execution, event)`：


当前本地 `huenrui_jiuwenswarm` 仓库 `jiuwenmate` 分支已有 `jiuwenswarm/server/jiuwenmate/ports/commit.py` 中的 `HostCommitPort`：`record` 对 `tool.intent`、`execution.paused`、`execution.final` 等关键事件等待 `ExecutionRepository.record_events` 返回；普通事件走后台 `CommitQueue`。仓储按事务保存事件，同一 `event_id` 与相同内容可幂等跳过，内容冲突会报错。该实现和组件测试证明宿主端具备关键确认路径，但尚未证明完整写工具调用链在真实持久化确认后才产生副作用。


### 3.4 实施顺序与开放门槛


本项未改变接口或状态，不新增迁移数据、配置开关或第二份分类来源。未来契约变更需同步所属 spec；状态和真实联调证据更新总计划 PA-15 及受影响节点。宿主意图可靠确认未验证前，不开放依赖该保证的写能力；M2c 通过前，AgentServer 不自动续做未完成 Request。子代理将来开放时，其写调用未接入同等意图屏障须禁用。

