---
id: S_02_session-conversation-store
title: Session 共享对话存储与执行状态隔离规约
type: S
author: Yanqing-Shi
author_email: toddsyq@gmail.com
modules:
  - openjiuwen/core/context_engine
  - openjiuwen/core/session
  - openjiuwen/harness
  - openjiuwen/agent_teams/harness
files:
  - openjiuwen/core/context_engine/schema/conversation.py
  - openjiuwen/core/context_engine/context_engine.py
  - openjiuwen/core/context_engine/context/context.py
  - openjiuwen/core/context_engine/context/message_buffer.py
  - openjiuwen/core/context_engine/conversation.py
  - openjiuwen/core/context_engine/processor/base.py
  - openjiuwen/core/context_engine/processor/forked/base.py
  - openjiuwen/core/context_engine/processor/offloader/tool_result_budget_processor.py
  - openjiuwen/core/session/agent.py
  - openjiuwen/core/session/internal/agent.py
  - openjiuwen/core/session/checkpointer/base.py
  - openjiuwen/core/session/checkpointer/conversation_store.py
  - openjiuwen/core/session/checkpointer/conversation_state.py
  - openjiuwen/core/session/checkpointer/inmemory.py
  - openjiuwen/core/session/checkpointer/persistence.py
  - openjiuwen/core/session/agent_team.py
  - openjiuwen/harness/deep_agent.py
  - openjiuwen/harness/subagent_runtime/session_manager.py
  - openjiuwen/agent_teams/harness/team_harness.py
  - openjiuwen/agent_teams/harness/native_harness.py
  - openjiuwen/core/single_agent/agents/react_agent.py
---

# Session 共享对话存储与执行状态隔离规约

## 1. 范围与前提

本规约定义显式绑定的对话数据和执行者 checkpoint 的边界。当前实现覆盖
`InMemoryCheckpointer` 与 `PersistenceCheckpointer`；后者复用配置好的 `BaseKVStore`。
宿主授权、租户存储作用域和 Session 操作锁由宿主提供，store 不重复取锁、不提供窗口 CAS 或运行 lease。
调用者须在同一持锁操作内完成 read、执行和最终 commit。

ContextEngine 已通过显式 Session binding 装载并保存共享窗口。绑定本身不创建或复制对话；
I-03 在 TeamHarness 建立 child Session 时，实际 Leader 继承显式主绑定，其他成员建立私有绑定。
Swarm 主绑定注入与生命周期接线仍属后续阶段。

## 2. 数据与接口

六个类型从 `openjiuwen.core.context_engine` 导出：

| 类型 | 当前契约 |
| --- | --- |
| `ConversationKey(session_id, conversation_id)` | 两个 ID 必须显式提供且为非空字符串，保持原始字面量；无隐式 main，不含 mode/profile/card。 |
| `ConversationSnapshot` | keyword-only；schema_version=1、messages、offload_messages；保存结构化 BaseMessage 及 metadata，不包含模型、工具或系统提示配置。 |
| `SessionConversationStore` | async create/read/read_since/commit/append Protocol。 |
| `ConversationVersion(record, generation, chunks, messages, appendable)` | 读者或写者所持记录状态：`record` 标识记录的一次创建，`generation` 每次整体重写加一，`chunks`/`messages` 为当前 generation 的块数与消息数；`appendable` 由 store 给出，表示下一次保存能否追加。`same_state()` 比较前四项。 |
| `ConversationUpdate(version, messages, offload_messages, complete)` | `read_since` 的结果：`complete` 为真时是整份记录，否则只是给定版本之后追加的消息与新 offload handle。旧单条目格式的记录 `version` 为 None。 |
| `ConversationBinding(key, store)` | 不可重定向的运行期引用；不进入 Session env/state 或 checkpoint。 |

Snapshot 允许执行途中未完成的工具调用。消息必须为 BaseMessage 列表；内存 offload handle 必须有对应 buffer。
文件型 offload 的引用可以存储，但路径访问、可移植性和模型输入合法性不由 store 判断。
冻结 dataclass 不冻结嵌套容器；store 的读写边界提供序列化隔离，修改返回对象不改变已保存记录。
`to_state()` 校验后返回深拷贝；`to_state(copy=False)` 只校验并返回 snapshot 自身的列表，
供立即序列化或独占该 snapshot 的调用方使用。KV store 的写入与读取都走后者：序列化本身就是隔离，
校验与序列化之间没有 await，不再额外拷贝整个窗口。

| 方法 | 行为 |
| --- | --- |
| `create(key)` | 幂等建立空记录；已有内容直接读取，损坏或未知 schema 也不能清空。仅由宿主在新对话创建边界调用。可能并发调用：只靠 KV `exclusive_set` 的原子性保证后到者不覆盖已有内容；数据库后端以“不存在才插入”的单条语句实现（PostgreSQL / SQLite `ON CONFLICT DO NOTHING`，MySQL `INSERT IGNORE`）。 |
| `read(key)` | 每次读取当前整份记录，无本地窗口缓存；不存在抛 CONTEXT_CONVERSATION_NOT_FOUND。 |
| `read_since(key, version)` | `version` 与当前记录同一次创建、同一 generation 且未超出时，只读取其后的块并返回追加部分（`complete=False`，无新内容时为空且不读块）；否则（含 `version=None`、记录被重写或重建、旧格式记录）返回整份记录（`complete=True`）。块缺失或数目与头部不符抛 CONTEXT_MESSAGE_INVALID，不跳过。 |
| `commit(key, snapshot)` | 整体重写：把整份消息与 offload 数据写成下一 generation 的单个块，再写头部，然后删除上一 generation 的块（删除失败只留下不再被引用的键并记录告警）。记录不存在时拒绝，不隐式 upsert。只解码头部以确定写入位置，不解码已存消息；头部不可读或为旧格式时以新的 record 标识替换，与原先覆盖行为一致。返回新版本。 |
| `append(key, base, messages, offload_messages)` | 写一个块（新消息与新 offload handle），再写头部。头部与 `base` 不符（他人已写、已重写、已重建或旧格式）、generation 已满或记录不存在时拒绝。只校验消息类型；新消息引用的 offload handle 须在追加后的记录中存在，由持有整份状态的调用方校验。返回新版本。 |

存储异常为 CONTEXT_EXECUTION_ERROR，保留 cause；损坏编码、非法消息或 schema 为 CONTEXT_MESSAGE_INVALID。
存储异常后不自动重试；写入可能成功而确认失败时，由宿主保持操作边界并判断结果。

## 3. Provider 与持久化边界

`checkpointer.conversation_store()` 同步返回同一 provider 持有的 store。
内存 checkpointer 使用独立 InMemoryKVStore；持久化 checkpointer 使用已有 KV 实例、连接及配置。
记录复用 pickle codec，以 `codec:base64(payload)` 文本封装每个条目。记录由头部与块组成：
头部 `{schema_version: 2, record, generation, chunks, messages}`，块 `{messages, offload_messages}`（只含该块新增的 handle）。
头部最后写入，是每次写入的提交点：读者只读取头部计数之内的块；在写头部之前中断的写入只留下未被引用的块，
下一次写同一位置时被覆盖。一个 generation 达到 `MAX_CHUNKS`（64）块后，下一次保存整体重写，
因此整份读取最多解码 64 个块。旧的单条目格式（头部键处直接是三字段 snapshot）仍可读取，
其后第一次保存整体重写为新格式；其他 schema 明确拒绝。只认识旧格式的 core 读取新格式时同样拒绝。

头部 key 为 `conversation/<encoded session_id>/<encoded conversation_id>`，各 ID 分别百分号编码；
块 key 为 `<头部 key>/<record>.<generation>/<index>`。随机 `record` 标识使删除后重建的记录不会被误认作旧记录。
原始冒号、斜杠和百分号不会混淆分量。key 中不含字面冒号，避免与任意 `<session_id>:` checkpoint 清理前缀相交。
执行者或整个 checkpoint Session 的 `release` 都不删除共享对话；对话生命周期接口留待宿主后续接入。

新增的 Checkpointer 方法不是 abstractmethod；未支持的实现（包括 Noop 和 Redis 扩展）调用时明确报
CHECKPOINTER_CONFIG_ERROR。第三方 checkpoint 若接收 binding，须实现同样的保存/恢复投影；本阶段未为其自动接入。

## 4. Session 绑定与 checkpoint 投影

`Session` 与 `create_agent_session` 新增 keyword-only `conversation_binding`，绑定默认 context。
`bind_conversation(binding, *, context_id="default_context_id")` 可在 pre_run 前显式绑定其他 context。
相同 key、相同 store 对象的重复绑定幂等；更换 key/store 或 pre_run 后增加绑定明确失败。
`get_conversation_binding(context_id)` 返回绑定或 None。context ID 中的点按 ContextEngine 既有规则替换成下划线，
该规范化不改变 ConversationKey。子运行的 Session ID 不必等于产品 ConversationKey 的 session_id。

两种已支持 checkpointer 的 AgentStorage 在保存和恢复时，都从 `global_state.context` 排除已绑定的 context ID。
投影不原地改写存量 checkpoint 或 live state；其他 context、global state 和 agent state 保持原有恢复行为。
无绑定时沿用完整旧快照。绑定但共享记录缺失时，不从旧 context 自动建档、回填或迁移。

`conversation_snapshot`（拷贝后校验）与 `validate_conversation`（原地校验，不拷贝）是装载边界的纯校验器；复制式交接的 `export_conversation` / `replace_conversation` 已移除，
对话不再通过复制或 receipt 在执行者之间转移。
旧 Session 历史处理不在本契约范围。

## 5. ContextEngine 读写与缓存

- `create_context` 对已绑定 context 每次都读取 store，包括缓存命中（`read_since`）；忽略 checkpoint context 与 history_messages，
  不回填、不自动 create。共享记录缺失/读取失败直接失败，不沿用旧缓存。曾绑定的缓存不能通过未绑定 Session 降级加载。
- 引擎缓存使用 `(executor session_id, normalized context_id)` 二元组，分量中的下划线不会发生字符串拼接碰撞。
  绑定后仍使用当前引擎的 processors、模型预算、workspace、系统提示和工具；共享数据不赋予工具权限。
- 恢复/切换边界要求可继续执行的完整工具序列，复用纯快照校验器；未闭合调用明确失败，不被当成空闲窗口。
  context 保存一份“已存部分”的私有拷贝（`_ConversationSync`：版本、已存消息的深拷贝、已存 handle 及其 batch 对象）。
  整份装载直接使用 store 新解码的对象，只为私有拷贝复制一次；之后的刷新若缓冲区与私有拷贝相同、记录未被重写，
  只读取追加部分并接到缓冲区之后，且与整份装载相同，装载后全部保留消息都算 history；无新内容时只读头部。
  缓冲区有未保存的改动、记录被重写/重建、存在待定的压缩结果或缓冲区有上限（`max_context_message_num`）时整份装载。
  装载或保存失败后丢弃私有拷贝，下一次装载整份读取。
- 写回比较后追加：缓冲区前段与私有拷贝按值相等、已存 handle 仍是同一 batch 对象且 generation 未满时，只把新消息
  （及新 handle）的拷贝交给 `append`；否则以整份拷贝 `commit` 重写。按值比较能发现直接修改已存消息的代码
  （例如改写工具调用参数），无需每条修改路径登记；比较的是对象字段，字符串共享，开销远小于序列化。
  usage 失效标记在每次装载时重新计算，不属于必须保存的内容：context 标记缓冲区时同样标记私有拷贝，
  所以模型切换（`rebind_model`）或 pop/set 等不改变已存部分的操作不会因此触发重写。
  同一次已装载的运行中，内存工作副本可以先持有调用、再追加对应结果；写回只发生在下述两个时点，
  所以除已登记的审批中断外，记录中的工具调用都有对应结果。
- 带待审批中断恢复时（`ReActAgent`）：已绑定窗口在共享记录装载成功之后才清除中断状态，装载失败时该审批仍可回答；
  未绑定窗口保持原有顺序，先清除再装载。
- 共享装载后清除本地 usage 报告/测量缓存，并使旧 provider usage 失效，按当前 counter/model 重算。
  保留该执行者上一次实际 LLM 请求窗口，用于检测其他执行者压缩/修改共享前缀后的 KV 失效范围。
  缓存实例的最后访问时间同样保留在本执行者内存，避免每次刷新使 idle TTL 重新起算；该时间不写入共享 record。
- 写回时点固定：每次模型请求之前（`get_context_window`，含本次窗口处理和压缩的结果）、正常结束的主动压缩，
  以及运行结束时的最终保存（`save_contexts` / `save_conversation`）；均在既有 processor 锁内提交已变化的共享数据。
  `add_messages` 只修改内存工作副本，不按每条消息写回。进程在两次模型请求之间异常退出时，
  上一次请求之后的 assistant 回复和工具结果不在记录中，已执行的工具可能被模型再次调用，这是已接受的代价。
  复用本地 message revision 记录成功保存的位置：只读窗口、无变化压缩和重复 flush 不全量重写。
  offload buffer 的修改、清空和恢复也计入本地变更；提交中发生的新修改不能误记为已保存。
  该位置不进入 checkpoint/store。store 头部的版本只供 `append` 防御性检查“记录是否已被他人改动”，不替代宿主 Session 操作锁；私有拷贝只用于判断追加还是重写，不是第二份消息权威，记录与它不一致时以记录为准。
  活跃压缩期间按原有语义入队的追加由当前持锁压缩者一起保存；进入存储提交后关闭该旁路，后续追加等待现有锁，
  并由下一个写回时点保存。
  不新增窗口锁，不重复取得宿主 Session 操作锁，不启动脱离操作生命周期的后台写入任务。
- `add_messages` 与同步 `set_messages/pop_messages/offload_messages` 的修改都暂存内存，由下一次模型请求或显式
  `await engine.save_contexts(session)` / `await context.save_conversation()` 保存。运行之外修改窗口的宿主操作
  （独立 rewind、审批批次清理等）须持锁并在返回前显式保存。
  `clear_messages` 空闲时直接保存，processor 已持锁时由该操作收尾保存。
- `save_contexts` 保存共享 context 到 store，Session 中只投影未绑定 context；保存部分共享窗口时保留尚未缓存的局部 context。
  缓存必须已通过当前 Session 装载相同 key/store 后才能保存，避免旧 Session 引用回写。
- 宿主决定式压缩（`compact_context`、自动桥接与 precompute，见 `compaction.py`）：草稿是推测性的内存副本，
  不读写共享记录；被拒绝、过期或 precompute 的候选不改变记录。只有安装后的结果由该操作收尾保存一次。
  草稿保留绑定本身：processor 据此把 offload 内容留在记录内（`in_memory`），不向 workspace 写文件，
  安装后的窗口因而能通过“只接受 provider 自有 offload”的写回校验。
  这类操作全程持有 processor 锁，收尾以 `save_contexts(..., processor_lock_held=True)` /
  `save_conversation(processor_lock_held=True)` 在已持有的锁内直接提交，不重复取锁（该锁不可重入）。
  收尾的保存与 `session.commit()` 位于 `install_scope()` 内：宿主 checkpointer 在这次 commit 里再次调用
  `save_contexts` 时同样直接提交，不等待自己的调用方；该范围随流程传给其内部启动的任务，范围之外的调用方仍需等锁。
  宿主把该能力接到在线 Session 时须持有宿主 Session 操作锁。

## 6. Offload、异常与兼容边界

已绑定窗口的官方和 forked offload processors 经各自公共 offload 入口使用 `in_memory` 表示；原文 buffer 与占位消息一起持久化到共享 provider，
不依赖执行者私有内存或工作目录文件。Budget/Window processor 的模型可见引用只描述实际存储类型，内存引用不附带虚构文件路径。
未绑定窗口保持既有文件/内存 offload 行为。共享装载或提交中的文件型/未知 offload 引用明确拒绝；不隐式迁移私有文件。

绑定窗口在读取、提交或 processor 操作失败/取消后，进入需刷新状态。后续追加、模型窗口和保存明确失败，直到显式
`create_context` / `load_conversation` 成功读取真实记录。取消继续传播，普通第三方 store 异常转换为框架错误并保留 cause。
确认丢失后不从旧内存重写或重放工具。初始输入保存失败不能进入模型调用。

宿主必须覆盖整个执行和最终保存的操作边界。当前 core 数据通道不证明主 Agent/实际 Leader 的宿主 key 注入、
Swarm 主绑定注入、旧历史、删除/归档/分叉/回退已经接通。

## 7. Harness 与私有执行者（I-03）

- Team Session/factory 接受 keyword-only `conversation_binding` 与 `checkpointer`；绑定须在 pre_run 前，不能重定向。
  已绑定 Team 创建 child 时继承父 checkpointer。实际 Leader 使用父绑定的同一 key/store，不按成员显示名称判断 Leader。
- 非 Leader 成员的私有窗口 key 由 Team 的 `team_id` 与成员注册名确定性派生（`Session.member_conversation_binding`），
  不保存身份映射，不取得任何锁，不提交 Team checkpoint；未命名执行者沿用 executor ID。
  模板 card ID 或显示名称不参与派生，避免多个成员复用同一模板时串写。首次使用时幂等创建空记录；
  同一 Session 内成员被移除后以相同注册名重建，沿用原窗口及其内容。因为没有登记，记录丢失无法与首次使用区分，会得到空窗口。
  `create_member_session` 返回的成员 Team Session 只携带该成员的私有绑定，不暴露主绑定，`team_id` 保持默认值，
  即成员 Team checkpoint 与 KV-cache 作用域同绑定能力加入之前一致。
- 专家 fork：已绑定成员运行时从 store 装载窗口，只注入引擎的 fork 上下文会被丢弃。in-process spawn 在成员私有窗口为空时，
  把 fork（含 fork 压缩结果）一次性写入作为起点，此后两个窗口互不关联；窗口已有内容（同名重建）时不覆盖。
  写入前丢弃尚未闭合的工具调用（fork 取自工具调用进行中）。fork 不携带 offload 原文，含 offload 引用时成员从空窗口开始并记录告警。
- `ConversationBinding.child(kind=..., identity=...)` 仅派生私有绑定，不创建记录。
  SubagentSessionManager 使用现有已持久化 subagent instance ID；嵌套子执行者还包含父 conversation 身份。
  子 Session 在 pre_run 之前绑定，并继承父 checkpointer；restore 读取已有窗口，不能用旧 checkpoint 填补缺失记录。
- DeepAgent 的显式绑定路径在最终返回/最终 answer 前 flush ContextEngine 并保存执行状态。
  NativeHarness 在 round finished、IDLE、PAUSED 或下一轮调度前等待最终保存。
  bound 路径提交失败直接失败，supervisor 终止，不自动重放 query 或执行排队请求；不把未确认保存当作成功完成。
  bound 路径上某一轮运行时异常（不是保存失败）时，该轮报告 failed 后回到 IDLE：不重放已消费的输入，
  supervisor 保持存活，下一条输入开启新一轮。未绑定路径保留一次自动重放。
  `NativeHarness.send` 先确认 harness 已启动且未终止，再做宿主 admission；向未运行的 harness 发送不会取得宿主操作。
  未绑定路径不在这些边界提交对话，保持绑定能力加入前的行为。
- Swarm Session 操作锁覆盖 chat 与模式切换的两个方向（删除和归档不在其内，保持宿主既有机制，预留后续接入）。普通 chat 在模式切换进行时不启动任务；
  排队请求取得锁后须重读模式。实际产品注入仍在 I-04，旧 Session 处理另议。

## 8. 依据与验证入口

- 跨仓设计：`jiuwenswarm:D-20261112-0530-session-conversation-window`，本规约落实 I-01/I-02/I-03。
- 行为测试：`tests/unit_tests/core/session/checkpointer/test_conversation_store.py`。
- Harness、真实模型请求和私有身份恢复：`tests/unit_tests/agent_teams/harness/test_shared_conversation.py`。
- 数据通道与真实 ReAct 请求测试：`tests/unit_tests/core/context_engine/test_shared_conversation.py`。
- 兼容回归：同目录 checkpoint 测试及 `tests/unit_tests/core/context_engine/test_conversation.py`。
