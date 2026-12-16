---
title: Persistent Agent F_04 历史设计输入
type: reference
author: LasVie
author_email: song.haoran@h-partners.com
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_04_contract-convergence
---

# Persistent Agent F_04 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 构造、协议与调用隔离。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_04_contract-convergence](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_04_contract-convergence.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

## 2. 特性定义与详细设计

### 2.1 背景、目标与范围


旧契约中的 epoch、执行权检查、控制轮询、提交查询、外部窗口协议和群资料通用模型不再符合这一责任划分。继续保留会要求调用方实现本期不消费的方法，也容易把旧版条件更新、围栏或精确恢复误当作当前保证。

| 输入或场景 | 本次收敛后的可观察结果 |
| --- | --- |
| 构造执行上下文或端口集合 | 旧执行代次、执行权句柄及已删除端口不能继续传入；必需注入记账、预算和窗口后端 |
| 构造事件或预算响应 | 接受现行事件与状态，拒绝旧字段、旧事件和非法组合；保留完整调用归属 |
| 群消息查询 | 专用消息结构表达撤回、排队背景与查询完整性，不再混用知识 Material 模型 |
| 继续原 Request | 保留 recovery_ref，不能指向本次 Execution；类型检查不等于已经实现续做 |
| 下游接入记账或存储 | 使用已明确的成功 / 失败与确认语义；实际队列、落盘和 JSON 编码由各自实现承担 |

本项包含 DTO、端口 Protocol、必需依赖的静态检查、公开符号调整及原绑定测试适配。不包含推理循环、运行记账调用、宿主队列、预算账户、窗口读写、归档格式、知识读取、续做查证或渠道发送；无需新增页面，前端独立验收不适用。

### 2.2 总体方案、关键决策与替代方案


实线表示本项的数据及构造检查路径；虚线表示后续消费或待接入的运行关系，不表示 PA-04 已完成相应运行链路。BaseKVStore 是注入依赖，WindowStore 是内部组件，二者不形成新的外部 ContextStore 端口。

| 决策 | 选择、依据与成立条件 |
| --- | --- |
| D-01 同进程契约简化 | 删除 epoch、authority_handle、执行权和控制轮询 / 提交查询结果；宿主负责同 Session 单一执行者。放弃本期租约围栏、超时查询及自动接管保证；跨进程需整体重设计 |
| D-02 保留原任务的恢复引用 | recovery_ref 统一指向原 Request 中待接续的 Execution，不新增 continuation。DTO 只做值校验，跨执行归属和调度由宿主及后续消费者核实 |
| D-03 一个记账方法，按事件分级确认 | 所有事件统一 await record；普通日志允许缺失，关键事件保证自身落盘。等待方式由宿主实现，Agent 不选择不同提交方法 |
| D-04 最终输出独立保障 | final.output_refs 保留候选引用；宿主在 final 成功前确认候选内容和交接信息已可靠保存，不将完整正文塞入 final，也不增加事件类型 |
| D-05 私有窗口依赖与外部资料分离 | 必需注入 BaseKVStore；内部存储格式留给 PA-10 / PA-11。群消息改用专用 DTO，知识继续使用 Material 系列模型 |
| D-06 字段校验与生成策略分开 | DTO 强制工具结果摘要、暂停负载和有限容量；脱敏、约 500 字摘要及实际事件产生由运行组件完成，类型注解不替代这些行为 |

以下方案来自原记录中的取舍，不新增未经讨论的候选：

| 候选 | 拒绝原因 | 重新评估条件 |
| --- | --- | --- |
| 保留 epoch 供未来使用 | 当前没有消费者；跨进程需要代次、超时查询及旧执行者失效处理的一整套协议 | 确认支持跨进程或卡死接管时 |
| record 拆成入队 / 落盘两个方法 | 让 Agent 选择持久化策略，增加与宿主耦合；现行契约通过同一方法表达不同确认点 | 确认新的传输架构时 |
| GroupChatPort 另传 group | 宿主可由 Session 定位群，重复传参会引入两份归属信息 | Session 与群的映射模型发生变化时 |
| PA-04 预设会话记录和归档结构 | 尚未实现对应消费者，白名单、JSON 字段编码和对象还原应由 PA-10 / PA-11 确定 | 相应存储特性设计及实现时 |
| 预算响应保留 unknown | 同进程调用失败直接抛异常；不需要跨进程结果查询协议 | 引入跨进程预算调用时 |
| 将 CommitPort 改名为记账 / 日志端口 | 现有名称可承载记账含义，改名只扩大无关改动 | 公共 API 统一命名调整时 |
| 所有关键事件等待全部前序日志落盘 | 普通展示日志缺失会阻断业务；final 的必要候选应单独保障 | 业务确需完整审计且另行设计可靠日志时 |

### 2.3 执行归属与端口集合

#### 2.3.1 ExecutionContext 与 InvocationRef

ExecutionContext 删除 epoch、authority_handle；保留 namespace、Agent、Session、Request、Execution、source_ref 六元归属，以及 config_version、config_fingerprint、principal_ref、startup_scope、source_scope、policy_revision、capability_snapshot。附录中未要求删除的配置和授权快照不能因为同进程而省略。


InvocationRef 不再含 epoch，其六个字段用于事件和群聊、知识、预算响应的关联。event_id 由六元归属和 local_seq 的规范 JSON SHA-256 派生，保留 source_ref 的区分；序号由后续执行适配分配。现行事件不可变、额外字段被拒绝，同 ID 不同提案须判冲突，不能覆盖。完整规则见 S_07 和 S_02。

#### 2.3.2 端口签名、依赖与校验边界

以下是源码中的完整签名摘要；架构里的 record(event)、admit(model_call_id) 等是省略执行上下文的概念写法，接入时不能据此省略 execution。

| 成员 | 真实方法 / 类型 | 成功及失败契约 |
| --- | --- | --- |
| commit，必需 | async `record(execution, event) -> None` | 普通事件接收入队后返回；关键事件等待自身落盘，final 另检查必要候选。调用失败抛异常，消费策略见第 2.4 节 |
| commit | async `read_execution_log(execution, execution_id) -> tuple[AgentEvent, ...]` | 同一 Session、同一 Request 的已保存事件，按 local_seq 排序，允许缺口；无事件返回空元组，读取失败抛异常 |
| budget，必需 | async `admit(execution, model_call_id) -> BudgetAdmission`；async `report(execution, model_call_id, usage) -> BudgetReport` | 准入 admitted / denied；回报 confirmed / rejected；调用失败抛异常 |
| window_backend，必需 | `BaseKVStore` 实例 | 构造只检查类型，不读写；真实持久化、隔离与工具不可访问性由宿主保障 |
| group_chat，可选 | async `recent_messages(execution, cursor=None, limit=20)`；async `search_messages(execution, query)` | 均返回 GroupMessagesResult，宿主按 Session 定位群并过滤授权消息 |
| knowledge，可选 | async `resolve(execution, query)`；async `read(execution, material_ref, version_ref)` | 均返回 MaterialReadResult；版本化知识契约沿用，读取适配由 PA-13 接入 |

删除 ExecutionAuthority、ControlPort、ContextStore、HistoryPort、GroupMaterialPort；PersistentPorts 的必需依赖从“执行权 / 提交 / 控制 / 预算”改为“记账 / 预算 / 窗口后端”。构造检查异步方法是否存在，不核验每个方法的完整 Python 参数签名，也不证明其返回值、授权或可靠性；响应仍须在消费边界重新校验并匹配归属。

当前集合还含 PA-14 后续新增的 workspace_access：提供时检查异步 resolve_read_scope；workspace_read 开启时必须提供。它不属于 PA-04 原始新增项，完整规则由 [S_04](../../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_04_tools-and-workspace.md) 维护。

预算响应中的 admitted 必须带 reservation_ref，denied 必须带 reason 且不能带 reservation_ref；confirmed 必须带 receipt_ref，rejected 必须带 reason 且不能带 receipt_ref。两者都匹配 model_call_id 和六元归属。去掉的是这两种响应的 unknown，ModelUsage 的 unknown、工具结果的 unknown 和知识查询的 unknown 仍合法，不能连带删除。

### 2.4 记账、日志缺口与最终输出

record 是事件唯一持久化通道。入口流只作实时展示，宿主消费流时不再次保存同一事件；已接收的宿主队列不随 Agent 实例清理而取消。本项定义这些交接义务，不实现服务端队列。

| 事件级别 | 返回保证 | 失败与后续行为 |
| --- | --- | --- |
| 普通事件 | 宿主已接收入队；不证明异步保存完成 | 调用或异步保存失败只记诊断，可重试或跳过；允许永久缺失，不要求在下一个关键事件前补齐 |
| tool.intent、execution.paused | 本事件已可靠保存 | 失败停止当前执行；写意图失败不能放行相应写操作 |
| execution.final | 本事件及 output_refs 引用的必要候选内容、目标与共享信息已可靠保存 | 候选缺失或关键保存失败必须失败，不能删引用后宣告完成 |

后续 EventEmitter 已将普通 record 调用失败处理为“记诊断后仍交出展示事件”；关键失败登记 fatal，抛 DEEPAGENT_RUNTIME_ERROR，并不交出该关键事件。模型及工具 Rail 阻止尚未开始的业务调用。该本地组件行为归 PA-05 / PA-15，不证明宿主 await record 的成功返回具有真实落盘保证。

候选输出仍用 output.proposed，final 只带引用。本次要交接的候选必须列入 output_refs；需要补交时沿用原 event_id / output_id，由宿主去重，不重跑业务任务。PA-05 已交接最终 message 回答；文件候选、完整补交与投递适配仍由 PA-08 和 AgentServer 实现。业务完成、候选保存和渠道送达是不同确认点。


### 2.5 事件收敛与载荷约束

旧契约共 13 类事件：删除 checkpoint.proposed、control.waiting、execution.suspended、window.activated，新增 execution.paused、window.switched，得到当前 11 类。Schema 唯一来源是 [events.py](../../../../../../openjiuwen/harness/persistent_agent/schema/events.py) / S_02，以下只展开本次差异和关键校验。



**暂停负载。** intercepted 实际是最多 64 项的不可变 tuple；JSON 序列化为数组，适合一轮多个被拦截调用，每项含 tool_call_id、tool_name、arguments（可读脱敏参数）。多个调用不能重复 tool_call_id，卡片展示方式由宿主决定。

| reason | intercepted | detail | 含义 |
| --- | --- | --- | --- |
| awaiting_confirmation | 至少一项，且调用 ID 不重复 | 可选 | 等待发起人对原生中断调用回复 |
| stopped | 必须为空 | 可选 | 主动停止，需明确要求继续 |
| budget_denied | 必须为空 | 必填非空白原因 | 额度不足 |
| context_unfit | 必须为空 | 必填非空白原因 | 最小必要上下文仍放不下 |
| error | 必须为空 | 必填非空白原因 | 可接续运行错误 |


schema_version 仍严格为整数 1。原记录明确旧协议未在生产落盘，不需要旧事件迁移或双版本兼容；若以后发现旧数据，须另行确认迁移，不能以本次假设静默解释它。

事件 DTO 保留容量限制：Text 最大 65536 字符、Reason 最大 4096 字符、引用最多 128 项，完整规范 UTF-8 事件最多 256 KiB。约 500 字的进度和工具摘要是生产策略，不是 DTO 字段上限；当前 PA-05 / PA-15 生成器已有相应限长与脱敏逻辑。DTO 验证非空、字段、身份和容量，不检测敏感信息是否已正确脱敏。

### 2.6 群消息、知识与内部存储结构

删除 CommitResult、AuthorityResult、ControlCommand、ControlResult，以及旧 schema/context.py 中带版本和条件更新的 8 个窗口结构。旧窗口 revision、head 更新和查询结果不再是本期实现待办；会话状态和归档格式分别由 PA-10 / PA-11 确定。

| 新增结构 | 当前字段及关键校验 |
| --- | --- |
| GroupMessage | message_id；sender_id、sender_name、sender_kind(human / agent)；带时区并归一化 UTC 的 received_at；可选 text；mention_ids、reply_to、attachment_refs；status(normal / edited / recalled)；严格布尔 queued_request，默认 false。撤回消息不得带 text，排队请求只作背景 |
| GroupMessageQuery | query、since、until、sender_id 至少一个查询条件；起止时间不能倒置；cursor 可选，limit 默认 50、严格正整数、最多 500。只有 cursor 不构成查询条件 |
| GroupMessagesResult | 继承六元调用归属；messages 最多 500 项；found 至少一条消息，可带 next_cursor；empty 无消息且无 next_cursor；incomplete 必须有 reason，可带部分消息，不能当作确定没有 |

KnowledgePort 继续使用 MaterialQuery、MaterialSnapshot、MaterialReadResult。MaterialSnapshot 是来源、范围、版本和完整性的引用，不是权限凭证。MaterialReadResult 仍区分 found / empty / forbidden / partial / unavailable / unknown，完整空结果必须有完整查询依据及水位；不能将无权、查询失败或部分结果改写成“没有资料”。完整校验与消费规则由 S_09 维护，PA-13 负责读取适配。


#### 2.6.1 收敛后的关键类、方法与接口定义

以下补充 2026-10-12 当前实现中直接承载本次契约调整的类；模块前缀为 `openjiuwen.harness.persistent_agent`。本项修改现有值对象及端口契约，不新增运行主体、服务端后端或独立执行函数。共享定义引用 F_01 / F_02，避免同一签名重复维护。

| 类 / 定义来源 | 变更类型与可见性 | 定义、关键属性及关系 |
| --- | --- | --- |
| [schema.execution.ExecutionContext](../../../../../../openjiuwen/harness/persistent_agent/schema/execution.py) | 修改；公开 | `@dataclass(frozen=True, kw_only=True)`，以全部身份、配置和授权字段构造，只有 `recovery_ref: str \| None = None` 可省略；字段表见第 2.3.1 节及 S_07。不持有执行权对象、锁或 epoch |
| [schema.protocol.InvocationRef](../../../../../../openjiuwen/harness/persistent_agent/schema/protocol.py) | 修改；公开 | 继承 ProtocolModel，仅保留六元身份；事件及预算 / 资料结果继承此类。创建与归属复核方法见 F_02 第 5.6 节 |
| [ports.PersistentPorts](../../../../../../openjiuwen/harness/persistent_agent/ports.py) | 修改；公开 | frozen、kw_only dataclass；所有成员初值 None，validate 强制 commit / budget / window_backend，提供可选端口时检查形状。定义、类型与完整方法见 F_02 第 5.6 节 |
| [schema.port_results.BudgetAdmission / BudgetReport](../../../../../../openjiuwen/harness/persistent_agent/schema/port_results.py) | 修改；公开 | 继承 InvocationRef；分别保留 admitted / denied 和 confirmed / rejected，凭据 / reason 默认 None；model_call_id 与 status 必传；不以 unknown 包装调用异常 |
| [schema.events.ToolIntentPayload / ToolCompletedPayload](../../../../../../openjiuwen/harness/persistent_agent/schema/events.py) | 修改；公开 | 继承 ProtocolModel；意图新增必填稳定 operation_id，结果必须有 result_summary；字段与可选值见第 2.5 节。类本身不分类读写、不派发工具 |
| [schema.events.PausedPayload / FinalPayload](../../../../../../openjiuwen/harness/persistent_agent/schema/events.py) | 新增暂停负载 / 修改终态；公开 | 继承 ProtocolModel；PausedPayload.reason 必传，intercepted=()、detail=None；FinalPayload.status 必传，output_refs / artifact_refs=()、reason=None；语义见第 2.5 节 |
| [schema.events.WindowSwitchedPayload](../../../../../../openjiuwen/harness/persistent_agent/schema/events.py) | 新增替代负载；公开 | 继承 ProtocolModel；archive_ref 与 window_seq 必传，只描述旧窗归档引用和新窗序号，不实现归档 |

DTO 按字段关键字构造，完整字段注解及默认值见上述来源。ExecutionContext 构造时将范围集合归一化为 frozenset；Pydantic 值对象构造 / model_validate 时触发以下校验，不需要调用方手动逐个调用 validator。


这些方法只校验 / 归一化值对象，不调用宿主，不创建或释放连接。`AgentEvent.create / proposal_digest / assert_same_proposal` 的定义由 [F_02 第 5.6 节](persistent-agent-f-02-execution-protocol-design.md#56-关键类方法与宿主接口定义)维护；event_type 与负载的映射在 events.py，由 AgentEvent 校验，不能靠负载类名推断事件分配和记账。

本次改变的跨模块接口是 CommitPort、BudgetPort、GroupChatPort、KnowledgePort 与 PersistentPorts 依赖集合；完整参数类型、默认值和返回类型引用 F_02 第 5.6 节，第 2.3.2 节说明本项差异。实现方仍是宿主，通过 PersistentBuildContext.ports 注入；没有新的注册中心或执行权 / 控制端口。工厂 `create_persistent_agent` 复用 [F_01 第 2.3.4 节](persistent-agent-f-01-spec-and-deep-agent-construction-design.md#234-关键类函数与构造接口定义)，正式控制复用 F_05 的 `abort_persistent_request`。普通 / 关键事件的完成点和失败策略见第 2.4 节；删除的类不能作为仍有效的接口引用。

#### 2.6.2 2026-10-12 补充修订：群聊读取契约

PA-06 的群消息背景需要“Session 游标增量读取＋当前 Request 触发位置回补”，游标以服务端确认的扫描进度为准。对本项定义的群聊契约做三处只增不改的补充：


由 PA-23 按新契约实现读取器，AgentServer 提供回补和可信扫描进度，PA-06 使用结果装配背景，PA-10 保存和恢复游标。

验证：`test_protocol.py` 新增 3 项，覆盖扫描位置与分页位置分开、`empty` / `incomplete` 携带或不带扫描位置、`unavailable` 不能带正文，以及 `recent_messages` 签名保持不变。回补区间的验收示例见 [F_06](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_06_window-assembly.md)：例：R2 由 M120 触发；R1 执行期间，群里在 M130 补充了 R2 的要求；R1 结束时游标为 M180。R2 执行时须读到 M130：它不在游标之后，也只出现在 R1 的临时背景里，已随结束整理删除。

### 2.7 独立验收要求与测试映射



构造测试用每个读写方法都会抛错的 UntouchedKVStore，证明构造不读写后端；绑定测试使用 InMemoryKVStore。两者都不能证明生产存储或跨重启恢复。

来源验证点在现行架构第 11～12 节、S_02 / S_07 / S_09 中按主题定位。以上场景由 PA-04 主责，后续运行场景由其所属特性维护：普通日志失败仍可关键记账归 PA-05；意图失败不执行写操作归 PA-15；final 必要候选保存和重交归 PA-08 / AgentServer；日志缺口及未决工具查证归 PA-17 / PA-18。它们在 M1、M2c 等节点汇合，不作为 PA-04 类型层完成的追加硬前置。

## 3. 依赖、实施影响与兼容性

### 3.1 实施顺序与模块索引

PA-04 在既有协议、构造和绑定上依次收敛调用身份 → 端口及返回值 → 事件与资料 DTO → 外层导出 → 测试替身与校验，再同步设计和 specs。实际模块位置如下：


PA-04 为 PA-05、PA-06、PA-07、PA-10、PA-13、PA-15、PA-17、PA-22、PA-23 提供契约前置；完整直接依赖及并行工作线只在统一开发计划第 2～3 节维护。各项取得其最小契约后可独立实现和模拟验证，不必等待整个宿主集成完成。PA-04 作为基础契约参与 M0，真实运行和故障验证仍按 M1 / M2c 等节点各自的完整门槛验收。

### 3.2 公共 API、迁移与保留行为


### 3.3 文档同步与未决问题


PA-04 的 DTO 和构造选择无新增待决项。生产容量计算及检查点、事件队列容量 / 限流 / 告警、存储格式兼容等仍由相应架构和下游方案确认；详见开发计划第 1.2 节、架构第 12.2 节。它们影响后续运行验收，不重新引入旧提交查询、条件窗口更新或跨进程围栏。

