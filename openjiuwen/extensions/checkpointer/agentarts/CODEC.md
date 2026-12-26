# AgentArts checkpointer 消息编码映射（CODEC.md）

本文精确记录 `openjiuwen/extensions/checkpointer/agentarts/` 插件如何把
agent-core 的 JSONL checkpointer 事件帧（`JsonlEnvelope`）编码为 AgentArts
记忆库 Session / Messages，以及如何解码恢复。修改映射前必须先更新本文与
`tests/unit_tests/extensions/checkpointer_agentarts/` 下的测试。

- 实现：`message_codec.py`（帧 ↔ Message 行映射与校验）、`client.py`
  （Session / Messages 数据面 HTTP 客户端）、`engine.py`（单会话远端引擎，
  与 `SingleSessionJsonlEngine` 同契约）、`checkpointer.py`
  （`AgentArtsCheckpointer(JsonlCheckpointer)`，复用既有重放与增量）。
- 格式标识：`openjiuwen/v1`（Session `meta.harness.format` 与行
  `meta.harness.codec` 一致）。插件拒绝读取格式标识不匹配的 Session。

## 目标与边界

沙箱销毁后，仅凭 `session_id` + 正常配置凭据（`base_url` / `space_id` /
`api_key`）即可完整恢复 agent-core 状态。五个存储域（`agent` / `agent-team` /
`workflow` / `workflow-graph` / session 快照）与本地 `jsonl` checkpointer 完全
一致：diff、增量、step 轨道、`_replay` 重放全部复用 `JsonlCheckpointer` 现有
实现，本插件只替换持久层（本地 append-only JSONL 文件 → 远端 Messages）。

不改动公共契约：`Checkpointer` / `CheckpointerFactory` 接口、既有
`jsonl` / `persistence` 行为均不变。本 provider 不被
`CheckpointerFactory.create` 自动 import，接入方需显式
`import openjiuwen.extensions.checkpointer.agentarts`。

多消息帧（reset / 多 delta / 工具对）的确定新消息按消息粒度投影（每 part
自带 role），对话上下文进入提取面；被保守跳过的历史重写不重复投影。该日志
不接管前端历史或工作目录。
GraphState 按字段保存，pending_node 按节点名保存 PendingNode 字段，
pending_buffer 每项保存 kind 和 fields，只允许 Message、TriggerMessage、BarrierMessage。

## jiuwenswarm 接入

设置 `CHECKPOINT_TYPE=agentarts-memory`、`AGENTARTS_MEMORY_DATA_ENDPOINT`（HTTPS
origin，不含 /v1/core）、`AGENTARTS_MEMORY_SPACE_ID` 和
`HUAWEICLOUD_SDK_MEMORY_API_KEY`（Bearer 凭据，非空优先；未设或为空时
回退旧名 `AGENTARTS_MEMORY_API_KEY`），可选
`AGENTARTS_CHECKPOINTER_EXTRACT_ENABLED=true|false|1|0`（记忆提取开关，
默认 false，非法值初始化时报错）。凭据变量名与 agentarts SDK 原生约定
一致，同机部署的所有 AgentArts 接入共享一组凭据。
每个租户使用独立授权的 Space 或具有会话级授权的身份。插件不会把本地
tenant_scope 拼入远端 ID，因此共享 Space 时必须保证会话 ID 全局唯一。
日志独占该 Session 主线，不能让 sync_turn 或 History 同时追加普通消息。
恢复从第一条开始分页加载。超限帧和不支持的 Python 对象会阻断保存。

## Session 身份

- 远端 Session ID = **原始 `session_id` 原样使用，不做任何派生**。agent 侧
  可直接用原始 session_id 精确过滤召回属于当前会话的记忆（记忆的 session
  归属与写入的远端 Session 一一对应，如 `list_memories?session_id=<原始 id>`）。
  超过 64 字符（平台 `[A-Za-z0-9_.-]{1,64}` 上限）时 `open` 明确报错，不做
  静默哈希——需要长 ID 的宿主应先缩短。
- 创建时写入 `meta.harness = {"format": "openjiuwen/v1", "kind":
  "agent-core-checkpointer", "session_id": <原始 id>}`。
- 打开已存在的 Session 时校验 `format` 与 `session_id`，任何不匹配（其他
  插件的 Session、版本不符、哈希碰撞）立即抛错，绝不把外来 Session 当成
  本 checkpointer 的日志。

## 总体规则

- 每个 JSONL envelope 一行 Message。帧的零基 `seq` 即行内偏移 `offset`：
  - 行 `id = "hmsg-<offset>"`，与服务端行号一一对应（服务端 `seq = offset + 1`）；
  - 批次 `prev_seq = offset`（服务端当前尾序号必须恰为它，否则 409 整批拒绝）；
  - 幂等键 `icp-<sha256(remote_id)[:16]>-<offset:012d>`；
  - 批次 `timestamp = int(envelope.ts * 1000)`（仅信息性）。
- 引擎逐帧一批（批大小恒为 1，上限 100 条 / 2 MiB 由编码层校验）。
- **读写仅支持 standard 布局**。`parts = 有序标准投影（0..N）+ 末尾 1..N 个
  data 分片`；data.content 拼接后是**完整原生 JsonlEnvelope**（含 `seq` /
  `payload` / `state` / `state_full` / `crc`）。投影单向生成、不从原帧删除
  字段、不参与恢复——恢复只走 data 段 + CRC（与本地 JSONL 完全一致）。
- `meta.harness.encoding` 缺失或不为 `standard` 时，解码抛出 `AgentArtsFrameError`。

## 字段级映射（record → Message / MessagePart）

来源 record 是一条 `JsonlEnvelope`（`v` / `seq` / `ts` / `ns` / `entity_id` /
`op` / `payload` / `crc`，见 `jsonl/codec.py`）；目标是 AgentArts Messages 的
一行 Message 及其 parts。所有映射在 `message_codec.encode_frame` / `decode_frame`
中实现，解码是其严格逆运算。

### 表 A：envelope → Message 顶层字段

| 目标字段 | 来源 | 规则 |
| --- | --- | --- |
| `id` | `envelope.seq` | `"hmsg-" + seq`（零基 offset）。解码时由服务端 `seq - 1` 反推并校验两者一致 |
| `role` | 投影 roles | 全部投影同角色时取该角色，否则 `system`；每 part 自带 role（服务端保留时逐位校验）。解码按同规则重算比对（part.role 剥离时宽容） |
| `parts` | 投影 + 原生帧 | 有序标准投影（0..N，按 part 原位置排列）+ 完整原生帧 data 分片（1..N，总在末尾） |
| `meta` | 帧头 + 编码信息 | JSON 字符串，仅含 `harness` 对象，见表 B；正文永不放入 `meta` |
| `skip_extract` | 开关 + 投影资格 | `extract_enabled` 开启且本行有投影 parts → `false`；其余 `true`（削减投影后重算）。见「记忆提取」 |
| `seq`（服务端回填） | — | `offset + 1`，恢复排序与 offset 反推的唯一依据 |
| `prev_seq`（请求级） | `envelope.seq` | 条件追加：服务端当前尾序号必须恰等于它，否则 409 整批拒绝 |
| `idempotency_key`（请求级） | `remote_id` + `envelope.seq` | `icp-<sha256(remote_id)[:16]>-<seq:012d>`，同 `(session, offset)` 重试返回原回执 |
| `timestamp`（请求级） | `envelope.ts` | `int(ts * 1000)`，仅信息性；恢复按 `seq` 排序，不用 `message_time` |

### 表 B：`meta.harness` 字段

| 字段 | 取值 | 来源 |
| --- | --- | --- |
| `codec` | `openjiuwen/v1` | 常量 `FORMAT`，与 Session `meta.harness.format` 同值；解码第一步校验 |
| `type` | `step` / `final` / `interrupt` / `upsert` / `clear` / `snapshot` | `envelope.op`；解码时与帧内 `op` 比对 |
| `encoding` | `standard` | 唯一写入与读取布局：投影（0..N）+ 完整原生帧分片 |
| `visibility` | `dialogue` / `runtime` | 行属性决定（见「总体规则」）；解码重算比对 |

### 表 C：MessagePart 形状（standard 布局）

每个投影 part **显式携带自身 `role`**（面向服务端未来的 `MessagePart.role`
能力；当前云侧可能剥离该未知字段，读取与回执校验对剥离宽容）。外层
Message.role 只在全部投影同角色时取该角色，否则 `system`。

| part `type` | part 字段 | 来源（context 消息） | part `role` |
| --- | --- | --- | --- |
| `text` | `text` | user / assistant 的可见文本（list[str] 以 `\n` 拼接） | 消息自身 role |
| `tool_call` | `tool_call.id/.name/.arguments` | assistant 的 `tool_calls[i]` | `assistant` |
| `tool_result` | `tool_result.tool_call_id/.content` | tool 消息的 `tool_call_id` / `content` | `tool` |
| `data` | `data.kind="custom"`、`data.content` | 完整原生帧 JSON 的顺序分片 | —（恒在末尾） |

投影排除：`system` 等内部角色消息、空文本、思考 / state / query 重复文本、
卸载表；非法 tool 标识或超限文本的消息跳过投影（原生帧无损保留）。

### 表 D：standard 行数据段载荷 = 完整原生帧

| 字段 | 说明 |
| --- | --- |
| `v` / `seq` / `ts` / `ns` / `entity_id` / `op` / `payload` / `crc` | 即 `JsonlEnvelope` 全字段（`fields_without_crc() + crc`）；`seq` 与行号 `offset` 必须一致，解码时校验 |

**可逆性**：standard 是唯一布局，`decode` 直接把 data 段组装成帧走本地
`jsonl.codec.decode_line` 的 CRC 校验，投影被篡改不影响恢复（单向）。
幂等确认比较豁免 `ts`（重试重建同 offset 帧取新时钟）。

## 投影增量判定（上下文基线）

引擎按 `(ns, entity_id)` 维护投影基线 `{context_id: [已投影消息]}`，随帧
提交成功推进；恢复（read_and_recover）时重放解码帧重建。判定规则：

| delta | 投影内容 |
| --- | --- |
| `append` | 全部消息（append 语义即新内容） |
| `reset` | 仅当基线是 reset 列表的**前缀**（纯尾部追加形态）时投影尾部——首次 reset 覆盖用户原话（`jws-e2e-mem-54096309e53e` hmsg-0 场景）；重启重放同内容不重复；**非前缀重写（历史被改写）不投影** |
| `replace_range[start:end)` | 仅当 `start >= len(基线)`（替换区间整个落在旧尾之后，纯追加）时投影全部新消息；**`start` 落在历史内的任何替换（重写 / 中间插入如 `[A,B,C]` 的 `[1,1)` 插 X 挪位 / `[1,3)` 混合改写）一律不投影**——拼接尾部的新旧无法从 delta 单独判定 |
| 多 delta 帧 | 逐个按上述规则处理，新消息按序合并 |

**保守原则**：对历史重写 / 插入，宁可漏投也不把挪位的旧消息当新内容重复送入
提取面。

基线（`{(ns, entity_id): {context_id: [messages]}}`）的帧语义与 `_replay`
对齐，写入与恢复共用 `apply_frame_projection`：

| op | 投影 | 基线 |
| --- | --- | --- |
| `step` / `final` | 按 delta 规则 | 应用增量推进 |
| `interrupt` | **不投影**（仅原生数据） | **应用增量推进**（中断帧的上下文同样演进） |
| `snapshot` | 无 | 替换整个实体表：清空全部 agent 基线后从快照 context 重建 |
| `upsert` | 无 | 单实体基线刷新为快照 context |
| `clear` | 无 | 删除该实体基线（墓碑） |

基线只影响投影；恢复语义始终由 data 段 + `_replay` 保证，两者互不干扰。

## part 预算与降级（动态共享）

- 单段 `data.content` ≤ 100 000 UTF-16 单元，不在代理对中间切断；
- 原生分片与投影**动态共享** part 预算（不固定配比）：上限 10
  （`PART_LIMIT`，假设服务端未来支持），当前云侧上限 10
  （`PART_LIMIT`，conf `part_limit` 默认值）；发出前断言
  `len(parts) <= part_limit`，**绝不向云侧发超限请求**；
- **原生无损优先**：data 分片自身放不下预算即 `AgentArtsFrameTooLargeError`
  明确失败，不截断、不拆行；
- 投影超出剩余预算时按优先级降级并记录日志：**用户输入 > 最终回答 >
  成对工具调用与结果 > 未配对工具 > 中间说明**；筛选后按原出现顺序
  （含消息内 text→tool_call 次序）排列；
- 单批请求体 ≤ 2 MiB（UTF-8 字节）：行字节 + 外层余量超预算时，先按同一
  优先级**逆序削减投影**（组级，成对工具不拆散）并重算外层角色 /
  visibility / skip_extract；削减到无投影仍超限（原生自身超限）才
  `AgentArtsFrameTooLargeError` 明确失败。

## 写入路径（engine.append）

1. `build_envelope(next_seq, clock(), ns, entity_id, op, payload)` —— 复用本地 codec；
2. `plan_projection(envelope, 基线)` 确定新消息 → `encode_frame`（投影 + 完整原生帧分片 + 预算断言）；
3. `POST /messages`：`prev_seq = envelope.seq`、幂等键、timestamp；
4. 解码回执核对：原生帧一致 + `verify_receipt_projections`——**按顺序、
   按数量**逐一比较投影内容，外层 `role` 与 `skip_extract` 必须一致，
   服务端保留的每个 `part.role` 逐位校验（剥离时跳过该位）；错误信息只
   含位置 / 类型 / 角色 / 内容摘要，**不携带对话全文**；
5. 成功后基线推进、`next_seq` 前移——失败则基线不动，下一轮重算同一增量。

**409 的两条路径**：幂等确认读回该 offset 行，`decode_frame` 后比较除 `ts`
外的全部字段，**并复用成功回执的投影核对**（请求 row vs 已提交行：顺序 /
数量 / 内容 / skip_extract / 外层 role）——同 offset 不同投影或不同提取
标志的提交不能确认成功；语义一致视为已提交（基线照常推进），不一致抛
`AgentArtsEngineError`，调用方应停止执行并从远端重新加载。

## 读取路径（read_and_recover）

- `GET /messages?sort_by=seq&order=asc`，`limit=100` 按 `offset` 翻页；
- 每行依次校验（失败抛 `AgentArtsEngineError`，**不截断、不跳过**）：
  1. `meta.harness.codec == "openjiuwen/v1"`；
  2. 行 `seq` 为正整数且 `id == "hmsg-" + (seq-1)`；standard 行 data 段内
     `seq` 必须与行号一致；
  3. parts 形状：data 前只允许 text / tool_call / tool_result 投影段；
  4. 数据段逐段 `{kind: "custom", content: str}`，拼接后 JSON 可解析；
  5. 帧字段完整且 **CRC32 有效**（复用 `jsonl.codec.decode_line`）；
  6. `meta.harness.type == 帧 op`；
  7. `skip_extract` 为布尔；`false` 行必须有投影段；
  8. 角色与 visibility：服务端保留 part.role 时严格重算比对（外层角色 =
     唯一投影角色或 system；dialogue 资格 = 存在非空 user/assistant 文本
     投影），**剥离时宽容跳过**；
  9. 连续性：帧 `seq` 从 0 起逐条递增；
- 重放（`_replay`）与计数器推进复用 `JsonlCheckpointer` 既有逻辑；随后
  重放 context 增量**重建投影基线**（只影响后续写入的投影增量判定）。

## 记忆提取（EXTRACTION）

会话日志流兼作记忆提取源——对话只上传一次，没有独立的对话补报路径。

- **开关**：conf `extract_enabled`（默认 `false`）。开启后带投影 parts 的行
  `skip_extract=false`；纯 data 行与关闭时恒 `true`。没有类型白名单：
  投影增量判定（基线 + 候选筛选）就是"哪些对话内容进入提取"的充分决定。
- **多消息帧不再丢失上下文**：reset / replace_range / 多 delta 帧的确定新
  消息按消息粒度投影（每 part 自带 role），首轮用户原话、工具对、最终
  回答都进入提取面；被压缩重写或重复的历史不重复进入。
- **判定只在写入时进行**：读取不依据当前配置重算 `skip_extract`，兼容全
  `true` 历史与新旧混写；回执的 `skip_extract` 与投影内容逐行核对。
- **云侧能力边界**：平台提取器只消费 `part.type=text`；`part.role` 是
  本插件的前瞻字段，当前云侧可能剥离——**角色归因的云端落地以实测为准**
  （见测试看护的云端探测项），勿把"丢字段或仅助手复述造成的召回"当成
  角色提取成功。
- **配套**：开启本开关时 `AgentArtsMemoryProvider` 应以
  `sync_turn_enabled=false` 构造，避免对话双上报。
- 工具参数与结果可能因此进入记忆，开启前应确认记忆库敏感内容策略。

## 段旋转（snapshot）

`should_rotate()` 沿用本地语义：净增量（按 JSONL 行字节 / 事件数，自上一条
snapshot 起）达到 `max_segment_bytes` 或 `max_segment_events`。
`rotate_with_snapshot(builder)` 在远端**追加一条** `op="snapshot"`、
`ns="session"`、`entity_id="*"` 的帧（payload 为全实体基线），随后重置计数
器。远端没有归档文件：重放语义由 snapshot 帧本身（替换整个实体表）保证，
与本地"旋转后新段以 snapshot 开头"效果一致；恢复时永远从第一条 snapshot
之后开始也没有信息丢失（snapshot 前的行在重放中被覆盖）。

## release / session_exists

- `release(session_id)`：retire 池内 handle 后 `DELETE /sessions/{id}`
  （远端软删：立即可读性消失，数据随后台清理）。
- `release(session_id, agent_id)`：只追加 `clear` 墓碑帧（与本地一致），
  不动远端 Session。
- `session_exists(session_id)`：远端只读探查（不创建 Session）。仅 Session 详情返回 404 且错误码为 `AgentArts.01020005` 表示缺失。Messages 404、分页提前结束、坏帧和断档均报错。

## 安全

- `base_url` 默认必须 `https://`（显式 `allow_insecure_http=true` 才允许
  `http://`，仅限测试 / 内网自建原型）；`api_key` 必须非空。
- TLS 和 CRC 无法证明写入者可信。远端编码和解码均拒绝含 `pickle_b64` 的帧，避免在重放中执行任意 Python 对象。需要此类状态的应用须先转换为受支持的结构化数据。
- 错误从不静默：`AgentArtsEngineError` 继承
  `SessionEngineBrokenError`，因此 `JsonlCheckpointer.post_agent_execute`
  的普通 I/O 容忍列表会把它重新抛出，而不是吞成 warning；
  `save_agent_step` / 恢复路径失败同样直接抛出。

## 测试看护（`tests/unit_tests/extensions/checkpointer_agentarts/`）

- `test_message_codec.py`：
  - standard 行形状（投影 part 显式 role、data=完整原生帧含 seq、外层角色
    单/多角色规则、非投影 op 纯 data、system 消息排除、state 留原生）；
  - 投影规划（append 全量、首次 reset 覆盖用户原话、重复 reset 去重、
    replace_range 重写跳过 / 尾部插入投影、多 delta 合并、基线跨帧推进、
    非法内容无投影但原生无损）；
  - 预算与降级（原生优先、动态共享、优先级序列、原顺序保持、发出前
    part_limit 断言、conf part_limit 校验）；
  - 往返一致性（附加字段、大载荷分片、snapshot / 墓碑、二次解码相等）；
  - 解码校验拒绝：错误 codec、id/seq 错位、data 内 seq 不符、CRC 篡改、
    非法投影类型 / 角色、skip_extract 非布尔或无投影却 false、meta.type
    与 op 不符、数据段拼接损坏；part.role 剥离宽容；
  - 提取语义（开关、visibility、**用户陈述不被助手复述场景**）；
  - 回执核对（**顺序与数量敏感**：重排 / 追加 / 丢失拒绝、外层角色与
    skip 不符拒绝、剥离角色 + 同序通过、错误信息不含对话全文）；
  - 保守基线（中间插入与挪位历史不投影、非前缀 reset 不投影、interrupt
    推进基线、snapshot/upsert/clear 基线语义、写入与恢复基线一致）；
  - 字节预算削减（低优先级先削、重算角色与标志、原生超限明确失败）；
  - 限制：分片不切代理对、远端 ID 映射确定性、幂等键形状、encode 不改输入；
  - **真实云端行快照**（可导入纯数据 `fixtures_rows.py`，真实环境捕获后
    离线转换为 standard，`_source` 注记来源）：三组形态的 decode、行身份
    与提取标志再编码不漂移、整会话重放重建消息序列。
- `tests/integration_tests/extensions/test_agentarts_engine.py`（localhost 模拟远端）：open 幂等与身份拒绝、顺序追加
  与恢复、双活冲突、故障光标不动、坏行 / 断档显式失败、snapshot 旋转、
  超限、幂等重放确认、同位不同内容拒绝、投影基线推进与恢复重建、
  回执投影核对（skip 翻转 / 丢投影失败）、**同 offset 不同 skip_extract /
  不同投影的 409 冲突拒绝、恢复基线与写入基线一致（含 interrupt）**。
- `tests/integration_tests/extensions/test_agentarts_checkpointer.py`（真实 checkpoint 流程）：销毁重建、resume
  点重建、工具对话投影往返、跨 snapshot 恢复、workflow / graph 域、
  release / session_exists、远端故障不吞、与本地 JsonlCheckpointer 同
  生命周期等价、extract_enabled / part_limit conf 校验。
- 云端实测边界（`jiuwenswarm-e2e` system test）：part.role 是否被服务端
  保留、提取器对多 text part 行的实际消费、非回声场景的召回来源。

## 演进约定

- 修改映射规则时同步修改本文与上述测试。
- 未合入上游的功能不做布局兼容：不兼容变更直接修改 standard 定义并
  重新生成快照（数据未上生产，无迁移负担）；合入上游后的不兼容变更
  才递增格式标识（`openjiuwen/v2` …）。
- 服务端 part 上限提升后，conf `part_limit` 上限（当前 10）与
  `PART_LIMIT` 默认值同步调整。
