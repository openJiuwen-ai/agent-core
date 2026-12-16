---
title: Persistent Agent F_18 历史设计输入
type: reference
author: LasVie
author_email: song.haoran@h-partners.com
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_18_output-handoff
---

# Persistent Agent F_18 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 结果与文件交接。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_18_output-handoff](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_18_output-handoff.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

## 2. 背景、目标与范围

### 2.1 背景与问题


- **没有文件交接。** Agent 无法说明“哪个文件要交给群里、怎样共享”。文件写进办公空间不等于群内可见（架构 §4.7）。
- **身份按 Execution 派生。** `_output_id` 由 `execution_id` 派生，同一成果在后续 Execution 中再次交接时必然得到新身份，服务端无法去重。
- **超长回答以暂停结束。** 回答超过事件容量时结局为 `paused(error)`，完整答案放进 `ExecutionEnding.pending_answer`；该字段被下一次 Execution 的保存覆盖，生命周期一直暂缓（F_17 D-08）。
- **暂停事件不能引用候选。** `PausedPayload` 没有 `output_refs`，暂停前已经完成的文件无处交出。
- **结束记账失败直接停止。** emitter 在关键记账第一次失败时即登记致命错误，没有“按原事件补交候选再重试”的路径。
- **确认事件的参数可能超出容量。** `redact_arguments` 只在 65536 字符处截断且不加标记；一次暂停最多 64 个被拦截的调用，合计可能超过整个事件 256 KiB 的上限，导致暂停记账失败。

### 2.2 目标与关键场景

| 场景 / 触发条件 | 当前行为 | 目标行为 / 可观察变化 |
| --- | --- | --- |
| 正常完成，有最终回答 | 一条 message 候选，身份按 Execution | 按内容派生身份的 message 候选；超长时拆成有序多段，照常 `final(completed)` |
| 模型调用 `share_file` 登记文件 | 不支持 | 调用时校验并登记；结束时按文件当时的内容生成 upload / attachment 候选 |
| awaiting_confirmation、budget_denied、context_unfit、error 暂停 | 不交接 | 交接已登记文件，暂停事件带 `output_refs`；不交最终回答 |
| 被接受的停止、取消 | 不交接 | 不变：不交接任何候选 |
| 任一文件在收尾时准备失败 | 不适用 | 整批不交接；正常完成改为 `paused(error)`，等待确认保留确认结局和现场；窗口留下恢复依据 |
| 结束事件记账失败 | 致命错误，入口抛异常 | 按原事件补交被引用的候选一次，再按原事件重试结束记账一次；仍失败才报告异常 |
| 后续 Execution 再次交出同一成果 | 新身份，可能重复投递 | 内容和发送信息不变时身份相同，服务端去重 |
| 被拦截的调用参数很长或很多 | 静默截断，可能超出事件容量 | 按事件容量预算生成脱敏摘要，截断时明确标记 |

### 2.3 本次范围与非目标

- 本次包含：两类候选来源及准备；`share_file` 工具；候选身份派生；回答分段；整批准备与失败处理；暂停事件引用候选；结束记账失败后的同一 Execution 内补交；同一确认链内登记的重建（按 Q-01 的结论）；窗口中的交接依据；会话状态记录退出 `pending_answer`（开发阶段无历史数据，直接删除兼容代码，见第 7 节）；确认事件参数摘要。
- 本次不包含：服务端的候选留存、发送检查、投递、回执与告知发起人（AgentServer，本文只列出需要的保证）；`link` 共享方式；向当前回复目标以外的群或会话发送；撤回或替换已送达的版本；`dependency_refs` 的填写（PA-22）；换窗时保留交接依据的实现（PA-11，本文只提出要求）；续做提示与执行日志整理（PA-17、PA-18）；确认卡片的展示（服务端与 PA-09）。

## 4. 总体方案与设计取舍

### 4.1 方案概览

模型在执行中调用 `share_file` 登记要交付的文件，登记只做校验并记入本次 Execution 的登记表。原生调用退出、结局锁定后，收尾阶段按结局决定交什么：完成时交最终回答和登记的文件，非停止的暂停只交文件，停止和取消不交。所有候选先整批准备（回答分段、文件重新授权并计算摘要、容量试算），任一失败则整批不交；准备成功后依次记账 `output.proposed`，再保存会话状态记录，最后记账结束事件。结束事件失败时，按原事件补交被引用的候选并重试一次。

```mermaid
flowchart TD
    T["模型调用 share_file"] --> R["校验路径与读授权<br/>记入本次登记表"]
    N["原生调用退出"] --> L["锁定结局（S-01）"]
    L --> K{"结局"}
    K -- "stopped / cancelled" --> E0["不交接"]
    K -- "completed" --> P1["准备：回答分段 + 全部登记文件"]
    K -- "awaiting_confirmation / budget_denied<br/>context_unfit / error" --> P2["准备：全部登记文件"]
    R -.-> P1
    R -.-> P2
    P1 --> OK{"整批准备成功？"}
    P2 --> OK
    OK -- "否" --> F["一项也不交（D-11）<br/>completed 改为 paused(error)"]
    OK -- "是" --> O["依次记账 output.proposed"]
    O --> S["整理窗口、保存会话状态记录"]
    E0 --> S
    F --> S
    S --> END["记账 paused / final（引用候选）"]
    END -- "失败" --> RT["按原事件补交候选一次<br/>再按原事件重试结束记账一次（D-07）"]
```

实线是收尾顺序，虚线表示登记表在收尾时被读取。服务端在结束事件落盘后才处理被引用的候选，交接不等于已送达。

### 4.2 关键决策

#### D-01 候选只来自最终回答与显式登记的文件

- 选择与依据：文本候选只取执行结束时实际交接的最终回答（含 `after_invoke` 改写后的内容）。文件由模型调用 `share_file` 显式登记，收尾时按文件当时的内容准备候选。登记成功表示文件已列入交付范围，不代表已经发送。`reply.delta`、`progress.updated` 的中间结论、工具结果、错误与暂停说明、推理内容都不会成为候选；写进办公空间但未登记的文件不会交出。
- 代价与成立条件：登记后模型仍可修改文件，交出的是收尾时的版本；收尾读取与服务端留存之间有时间差，由 D-04 / D-05 的摘要核对兜住。
- 实现体现：第 5.2、5.7 节；PA-08-V-01、V-02、V-04。
- 确认依据：开发者 2026-10-14 决策 D1。

#### D-02 投递目标由程序固定为当前 Request 的回复目标

- 选择与依据：文本和文件候选的 `target_ref` 一律由程序设为当前 Request 的回复目标：新任务和续做取 `RequestInput.reply_target`，确认恢复取等待现场的 `reply_target`（与 PA-05 相同）。`share_file` 不提供目标参数，模型只选择交付内容，投递归属由程序控制。
- 代价与成立条件：不支持向其他群或会话交付；私聊、定时任务的目标是否支持上传群空间由服务端投递策略决定。
- 实现体现：第 5.3 节；PA-08-V-01、V-03。
- 确认依据：开发者 2026-10-14 决策 D2。

#### D-03 正常完成与非停止暂停交接，停止和取消不交接

- 选择与依据：`completed` 交接最终回答和登记文件；`awaiting_confirmation`、`budget_denied`、`context_unfit`、`error` 暂停只交接登记文件，模型过程片段不作为最终回答；被接受的 `stopped`、`cancelled` 不交接任何候选。`PausedPayload` 新增 `output_refs`，服务端对暂停事件引用的候选给出与 final 相同的保证。等待确认时先交出的文件，确认后若内容或说明变化，形成新候选再次交付，此前版本不撤回、不替换；完全相同的由服务端去重。
- 代价与成立条件：修改事件协议、架构 §6.2 与 S_02；暂停记账也要等被引用的候选保存好，候选缺失时暂停记账失败（适用 D-07）。等待确认时先交出的版本可能早于确认后的修改送达。
- 实现体现：第 5.3、5.6、5.7 节；PA-08-V-05。
- 确认依据：开发者 2026-10-14 决策 D3，以及同日对“确认后文件变化再交新版本”的确认。

#### D-04 / D-05 文件候选带内容摘要，服务端读取、核对并留存交接版本

- 选择与依据：Agent 先将文件保存到办公空间，再登记。收尾时 Agent 经 PA-14 授权路径读取文件，计算 `sha256` 内容摘要与大小，写入候选的 `file_ref`（`sha256:<64 位小写十六进制>`）、`file_path`（逻辑相对路径）和 `file_size`。服务端保存候选时按逻辑路径读取文件，核对大小与摘要，一致才留存为本次交接的不可变版本；之后的投递及发送失败重试都使用该版本。PA-14 的观察版本是 stat 元数据的哈希，不能判断内容是否变化，因此不用于交接。
- 代价与成立条件：收尾时要完整读取每个登记文件。读取分块进行，边读边计算摘要并累计实际读取的字节数，超过有效上限即停止并按准备失败处理，不把整个文件加载到内存；`file_size` 记录实际读取的字节数。上限可配置，开发默认 32 MiB 只是占位，正式值由服务端对齐，双方使用同一有效限制；事件 Schema 只要求非负整数，不固化这一上限（Q-04）。收尾计算摘要后、服务端读取前文件被改动时摘要不符，候选按未保存处理，结束事件失败（第 5.9 节）。
- 实现体现：第 5.3 节；PA-08-V-03、V-04、V-15。
- 相关候选：R-04、R-05。
- 确认依据：开发者 2026-10-14 决策 D4 / D5。

#### D-06 `share_file` 按无外部副作用工具分类


#### D-07 同一 Execution 内结束记账失败后补交并重试一次


#### D-08 候选身份在 Request 范围内按内容派生

- 选择与依据：程序按租户、Agent、Session、Request、目标、共享方式和实际交付内容派生 `output_id`：

  ```text
  output_id = "out_" + sha256(规范 JSON{namespace_id, agent_id, session_id, request_id,
                                       target_ref, share_mode, content})[:32]
  message 的 content = {answer_sha256, segment_index, segment_count}
  文件的 content    = {file_sha256, file_size, file_path, caption}
  ```

  相同成果复用身份；内容或影响发送的信息（目标、共享方式、文件路径即文件名、说明、分段位置）变化则生成新身份。message 分段的身份包含整段回答的摘要和段数，避免两份不同回答恰好有一段相同而被服务端合并、导致后一份缺段。新 Execution 生成新事件，不保证逐字重放旧回答；Agent 自主查证并决定继续工作还是再次交接（架构 §8.3.2 续做规则 3），服务端负责去重和投递。
- 代价与成立条件：同一 Request 内完全相同的成果只投递一次，模型有意重复发送也会被去重。替换 PA-05 现有的按 `execution_id` 派生。
- 实现体现：`candidate_output_id`（第 5.2.2 节）；PA-08-V-08。
- 确认依据：开发者 2026-10-14 对 D8 的确认。

#### D-09 超长最终回答拆成有序消息候选

- 选择与依据：回答超过单事件容量时，拆成多个 message 候选，每段同时满足字符与完整事件字节限额，所有分段按顺序列入结束事件的 `output_refs`，拼接后与原文完全一致，服务端按该顺序处理和发送。分段在限额内优先从最后一个换行处断开，否则按字符边界断开。分段按本 Request 任一 Execution 的最宽事件计算（execution_id 与 source_ref 取 512 个四字节字符的最长标识、最大序号、最长时间格式，其余身份与目标取实际值），不随本次 `local_seq`、时间或 Execution 变化，保证同一回答在不同 Execution 中切出相同的段，D-08 的身份才能复用；每段不留下只含空白的内容，否则按“回答无法分段”的准备失败处理。超长回答不再以暂停结束，`ExecutionEnding.pending_answer` 退出新流程（D-11）。
- 代价与成立条件：回答段数加文件数不超过 128 个引用；超出时按整批准备失败处理（D-11）。
- 实现体现：`split_answer`（第 5.2.2 节）；PA-08-V-09。
- 确认依据：开发者 2026-10-14 决策 D9。

#### D-10 文件共享支持 upload 与 attachment


#### D-11 任一文件准备失败时整批不交接，恢复依据保存在窗口中


#### D-12 文件登记从窗口中的执行事实确定性重建

- 选择与依据：恢复时由程序识别窗口中的 `share_file` 调用及其工具结果，重建文件路径、共享方式、说明和登记关联。只识别本工具自己产出、内容未被改动的结构化成功结果（第 5.3 节的固定格式，内容校验值须与路径、共享方式和说明重新计算的结果一致；校验值只是内容校验，不是签名：它能发现保留原校验值、改动了路径、共享方式或说明的结果，但不能证明结果一定来自本工具，也发现不了同时重算校验值的改写（Rail 属于受信的宿主代码））；以下都按“未登记”处理，由模型自行重新登记：PA-10 / core 的“未纳入”说明、原生“[Interrupted]”结果、补位“结果未取得”、控制 Rail 的拒绝说明、被宿主 Rail 改写过的结果。只扫描当前登记范围（窗口中最后一个结束标记或执行头之后）的消息：不会把其他 Request 的登记交给当前回复目标；新任务、崩溃续做与非确认暂停后继续都追加执行头，各自开启新的登记范围，此前的登记只作依据；确认恢复不追加执行头，沿用本确认链的登记（2026-10-16 按 [F_20](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md) Q-03 修订）。已处理项的识别交给 D-08 的身份与服务端去重：未变化的成果再次交出时身份相同、不会重复投递。停止后明确继续时，旧登记作为恢复依据保留在窗口中，由 Agent 检查文件、授权和交接状态后决定沿用（重新调用 `share_file`）、重新登记或继续工作，程序不因此自动发送。
  收尾时，程序先同步实时窗口，再从最终窗口重建有效登记并据此准备候选：只认所有 Rail 处理完成后，窗口中仍为固定格式的 `share_file` 成功结果，规则与确认恢复相同。内存中的登记表只用于调用时的合并与 64 项上限（2026-10-14 独立审阅后修订：原写法“收尾按内存登记表准备”会把宿主 Rail 已阻断的登记交出）。
  确认恢复时（Q-01），程序在恢复入口加载窗口后、原生恢复之前，把当前确认链的有效登记写入本次 Execution 的登记表，之后模型调用 `share_file` 与之合并：相同规范化路径与共享方式只保留一项，说明取最新一次有效登记，顺序取首次；64 项上限作用于合并后的集合，因此调用时就能看到超限。被宿主 Rail 改写的登记在调用时已写入登记表，仍计入上限（偏保守）。
- 代价与成立条件：重建依赖工具结果在窗口中完整保留；换窗（PA-11）须保留依据。
- 实现体现：`rebuild_registrations`（第 5.2.2 节）；PA-08-V-11。
- 确认依据：开发者 2026-10-14 决策 D12、Q-01，以及同日对“停止后继续由 Agent 决定”的确认。

#### D-13 确认事件使用可截断的脱敏摘要，完整参数留在中断状态中

- 选择与依据：暂停事件中的被拦截调用按事件容量预算生成脱敏摘要：先扣除 `output_refs`、`detail` 等其余字段，再把剩余预算在各调用之间平均分配、未用完的预算依次补给其他调用；需要截断时按字符边界截断并设 `arguments_truncated=true`，让确认人知道看到的是摘要。确认人可以依据明确标注为截断摘要的内容批准，批准关联完整的被拦截调用（交互 ID）；恢复执行使用中断状态中保存的完整参数（PA-10 已核对窗口、`ai_message` 与中断条目的调用一致）。
- 代价与成立条件：接受确认人可能未看到全部参数细节。属于 PA-05 的确认事件生成，卡片展示由服务端与 PA-09 负责。
- 实现体现：第 5.3 节；PA-08-V-12。
- 确认依据：开发者 2026-10-14 决策 D13 及对 D13-A 的确认。

#### S-01 停止沿用 PA-05 的结局锁定边界

- 选择与依据：结局锁定前被接受的停止参与结局判定，并阻止候选交接；锁定后不再接受停止，也不改写已锁定的结局。锁定本身不表示状态已保存、结束事件已落盘或候选已送达。
- 实现体现：沿用 [entries.py](../../../../../../openjiuwen/harness/persistent_agent/execution/entries.py) 的 `_lock`；PA-08-V-13。
- 确认依据：开发者 2026-10-14 决策 S1。

### 4.3 替代方案与排除理由

| 候选 / 关联决策 | 候选目的与关键差异 | 拒绝或暂缓原因 | 重新评估条件 |
| --- | --- | --- | --- |
| R-01 / D-01 写进约定目录即自动交出 | 免去显式登记 | 违背“文件写好不等于群内可见”，草稿可能被误发 | 无 |
| R-02 / D-01 从最终回答中解析交付声明 | 免去工具 | 控制语法混进公开文本；格式写错时文件被悄悄漏掉 | 无 |
| R-03 / D-02 模型从白名单中选择目标 | 支持跨群交付 | 越出 Session 与当前群的发送检查，需要新的白名单契约 | 出现跨群交付需求时 |
| R-04 / D-04 用 PA-14 的观察版本代替内容摘要 | 不用读全文件 | 观察版本是 stat 元数据哈希，不能判断内容变化，D-08 无法按内容派生身份 | 无 |
| R-05 / D-05 新增端口由 Agent 上传文件字节 | 不依赖服务端读取办公空间 | 多一个端口契约；办公空间由宿主提供，服务端可直接读取 | 跨进程部署且服务端不能读取办公空间时 |
| R-06 / D-03 暂停时不交、跨 Execution 携带登记 | 不改暂停事件契约 | 暂停后同一 Session 可先处理其他 Request，需按 Request 保存和清理登记 | 无 |
| R-07 / D-08 身份按 Execution 派生、续做时新身份 | 实现简单（PA-05 现状） | 同一成果在后续 Execution 中再次交出会重复投递 | 无 |
| R-08 / D-09 超长回答转为文件或保持 paused(error) | 不拆分消息 | 转文件需要程序写办公空间且所有目标都要支持附件；保持暂停则用户收不到回答 | 无 |
| R-09 / D-11 按 Request 保存未交接集合（方案 B） | 程序可直接重放 | 需定义清理规则（服务端取消暂停任务后残留）并扩展记录结构；开发者选择 A′ | A′ 在换窗后无法保留依据时 |
| R-10 / D-07 无限重试或多轮补交 | 提高成功率 | 关键记账失败必须停止；一轮补交已覆盖候选异步保存失败 | 无 |

## 5. 详细设计

### 5.1 模块责任与关键不变量

- **`share_file` 工具（新增）**：校验路径与读授权，登记到本次 Execution 的登记表，返回结构化结果。
- **交接模块 `execution/handoff.py`（新增）**：身份派生、回答分段、登记重建、整批准备、按顺序记账候选、结束记账与补交。
- **执行入口（PA-05，修改）**：`_finish` 改为调用交接模块；超长回答的暂停分支删除。
- **emitter（修改）**：提供不登记致命错误的结束事件首次记账与按原事件重交。
- **会话状态记录（PA-10，修改）**：结束信息不再携带 `pending_answer`，结束标记补充交接摘要与未交接原因，记录版本保持 1。
- **服务端（JiuwenSwarm）**：候选留存、核对、去重、投递与发送（第 5.11 节）。

本次须保持的不变量：

- **HI-1 来源受限：** 只有最终回答和显式登记的文件会成为候选（PA-08-V-01、V-02、V-04）。
- **HI-2 目标由程序设定：** 候选的 `target_ref` 只来自当前 Request 的回复目标（PA-08-V-01）。
- **HI-3 整批原子：** 一次结束要么交出整批准备好的候选，要么一项也不交（PA-08-V-06）。
- **HI-4 引用即保存：** paused / final 成功时，其 `output_refs` 引用的候选已可靠保存（服务端保证，PA-08-V-15）。
- **HI-5 身份按内容：** 同一 Request 内相同成果得到相同 `output_id`，任何影响发送的信息变化都得到新身份（PA-08-V-08）。
- **HI-6 停止与取消不交接**（PA-08-V-05）。
- **HI-7 分段无损且确定：** 分段拼接等于原文；相同输入在任何 Execution 中切出相同的段（PA-08-V-09）。
- **HI-8 以最终窗口为准：** 交出的文件只来自最终窗口中当前确认链内仍为固定格式的 `share_file` 成功结果；被宿主 Rail 改写或阻断、被说明或补位替换、中断的结果都不交（PA-08-V-11、V-17）。

### 5.2 关键类与函数设计

以下为目标设计，路径与名称在实现时如有调整同步本节。

#### 5.2.1 关键类定义与说明

| 类名 / 所属模块 | 变更类型与可见范围 | 职责与边界 | 继承 / 实现 / 组合关系 |
| --- | --- | --- | --- |
| [share_file.py](../../../../../../openjiuwen/harness/persistent_agent/execution/share_file.py) 的 `ShareFileTool` | 新增；内部 | 校验参数、授权、路径与文件，写入登记表，返回结构化结果；不读取文件内容 | 继承 `Tool`；组合 `WorkspaceAccessPort`、`ExecutionContext` 与本次的登记表；授权与路径解析复用 PA-14（第 5.11 节） |
| [share_file.py](../../../../../../openjiuwen/harness/persistent_agent/execution/share_file.py) 的 `ShareFileRail` | 新增；内部 | 启用 `workspace_read` 时由 Spec 装配，`init` 注册 `share_file`，`uninit` 移除 | 继承 `DeepAgentRail`，不注册回调 |
| [handoff.py](../../../../../../openjiuwen/harness/persistent_agent/execution/handoff.py) 的 `Registration` | 新增；内部 | 一项登记：逻辑路径、共享方式、说明；顺序由登记表的插入顺序保持 | 冻结 dataclass |
| [handoff.py](../../../../../../openjiuwen/harness/persistent_agent/execution/handoff.py) 的 `PreparedBatch` | 新增；内部 | 一次结束的候选批次：按投递顺序的负载、回答段数、文件（路径、共享方式、output_id）、准备失败项；`output_refs` 由负载派生 | 冻结 dataclass |
| [handoff.py](../../../../../../openjiuwen/harness/persistent_agent/execution/handoff.py) 的 `HandoffFileError` | 新增；内部 | 文件检查失败，只带类别，不带宿主路径或诊断；不跨出模块边界 | 继承 `ValueError`，与 PA-14 的 `WorkspacePathError` 同一做法 |
| [control.py](../../../../../../openjiuwen/harness/persistent_agent/execution/control.py) 的 `ExecutionControl` | 修改；内部 | 增加本次 Execution 的登记表 `registrations: dict[tuple[str, str], Registration]` | 沿用 |

##### ShareFileTool

| 关键方法签名 | 职责与调用条件 | 参数与返回值说明 | 异常与副作用 |
| --- | --- | --- | --- |
| `async def invoke(self, inputs, **kwargs) -> ToolOutput` | 模型调用时 | `file_path`（逻辑相对路径）、`share_mode`（`upload` / `attachment`）、可选 `caption`；返回第 5.3 节的结构化结果 | 按第 5.11 节分层检查，任一项不通过返回失败结果、不登记；合并后超过 64 项时拒绝；成功时写入登记表（同一规范化路径与共享方式只保留一项，说明取最新一次，位置取首次） |

#### 5.2.2 关键函数定义与说明

| 函数 / 所属模块 | 完整签名与变更类型 | 职责与调用方 | 输入输出及行为约束 |
| --- | --- | --- | --- |
| `handoff.candidate_output_id` | `def candidate_output_id(execution: ExecutionContext, target_ref: str, share_mode: str, content: dict) -> str`；新增 | 准备批次时派生身份 | 按 D-08 的规范 JSON 计算；同输入同输出 |
| `handoff.split_answer` | `def split_answer(text: str, room: int) -> list[str] \| None`；新增 | 准备最终回答 | `room` 为最宽事件中正文可用的字节数（D-09）；换行优先，不留下只含空白的段；拼接等于原文；有段会只含空白时返回 None |
| `handoff.rebuild_registrations` | `def rebuild_registrations(messages: list) -> list[Registration]`；新增 | `_finish` 收尾准备候选前（HI-8），以及确认恢复入口在原生恢复之前（Q-01） | 只扫描最后一个结束标记或执行头之后的消息；只识别 `share_file` 调用组内、固定格式的成功结果；同一规范化路径与共享方式取最新说明、保持首次位置 |
| `handoff.merge_registration` / `registration_result` | `def merge_registration(registrations: dict, registration: Registration) -> bool`；`def registration_result(registration: Registration) -> str`；新增 | `share_file` 与重建共用 | 前者合并并在超过 64 项时返回 False、不修改登记表；后者生成第 5.3 节的固定 JSON |
| `handoff.read_scope` / `resolve_shared_path` | `async def read_scope(execution, access) -> WorkspaceReadScope`；`def resolve_shared_path(scope, requested: str) -> ResolvedWorkspacePath`；新增 | 授权层与路径层，复用 PA-14 | 端口异常与身份不符都转为 `unknown`；路径拒绝沿用 PA-14 的类别 |
| `handoff.check_shared_file` | `def check_shared_file(resolved: ResolvedWorkspacePath, max_bytes: int) -> None`；新增 | `share_file` 调用时，在线程中执行 | 第 5.11 节文件层：不跟随末级符号链接、非阻塞打开，打开后核对类型与设备号、inode；当前大小超过上限即失败；不读内容 |
| `handoff.read_for_handoff` | `def read_for_handoff(resolved: ResolvedWorkspacePath, max_bytes: int) -> tuple[str, int]`；新增 | `prepare_batch` 对每个文件在线程中调用 | 文件层检查后分块读取，边读边算 sha256 并累计实际字节数，最多读到上限加一字节即失败；返回（`sha256:<hex>`，实际字节数）；不返回、不记录文件内容 |
| `handoff.prepare_batch` | `async def prepare_batch(execution, access, target_ref: str, answer: str \| None, registrations: list[Registration], max_bytes: int) -> PreparedBatch`；新增 | `_finish` 在锁定结局后调用 | 回答分段、文件重新授权与读取、身份派生、引用数核对；失败项全部收集在 `failures` 中，此时不带任何负载；不产生事件 |
| `handoff.describe_failures` | `def describe_failures(failures) -> str`；新增 | `_finish` 写 detail 与结束标记 | `<逻辑路径>: <类别>` 以分号连接，列前 5 项并注明总数，不超过 4096 字符 |
| `handoff.hand_off` | `async def hand_off(emitter: EventEmitter, batch: PreparedBatch) -> tuple[AgentEvent, ...]`；新增 | 准备成功后 | 依次记账 `output.proposed`，返回事件对象供 D-07 重交；普通记账失败不停止执行 |
| `emitter.widest_size` | `def widest_size(execution, event_type, payload, *, any_execution: bool) -> int`；新增 | 回答分段与确认摘要预算 | 最大序号、最长时间格式下的事件字节数；`any_execution` 时 execution_id 与 source_ref 也取最长 |
| `emitter.EventEmitter.emit_ending` | `async def emit_ending(self, event_type: EventType, payload: Any, proposals: tuple[AgentEvent, ...] = ()) -> AgentEvent`；新增 | `_finish` 与群参与判断（[participation.py](../../../../../../openjiuwen/harness/persistent_agent/execution/participation.py)）记账所有 paused / final | 首次失败不登记致命错误；按原事件重交 `proposals`（其中失败只记诊断）后按原事件重试一次；再失败登记致命错误并抛运行异常；重交的事件不再次进入展示队列 |
| `emitter.EventEmitter.emit_if_fits` | 删除 | — | 由回答分段替代 |
| `entries._finish` | 修改：增加 `spec` 参数 | 执行与恢复入口 | 整批准备 → 交出 → 保存 → `emit_ending`；准备失败按 D-11 调整结局 |
| `entries._fit_intercepted` | `def _fit_intercepted(context, paused: dict) -> dict`；新增 | `_finish` 记账等待确认暂停前 | D-13：扣除其余字段后平均分配预算，未用完的补给其他调用；截断时设 `arguments_truncated=true` |
| `entries._rebuild_registrations` | `def _rebuild_registrations(context) -> None`；新增 | 启用 `workspace_read` 时的确认恢复入口 | 把加载后窗口中确认链的有效登记合并到登记表，用于调用时的上限 |
| `entries._effective_registrations` | `async def _effective_registrations(context, spec) -> list[Registration]`；新增 | `_finish` 准备候选前 | 启用 `workspace_read` 时先 `sync_native` 同步实时窗口，再从最终窗口重建有效登记（HI-8）；未启用时为空 |
| `session_state.sync_native` / `window_messages` | `async def sync_native(context) -> None`；`def window_messages(session) -> list`；新增（由 `ExecutionStateStore._sync_native` 提出） | `_finish` 与会话状态保存 | 前者让原生 Agent 把实时窗口与 DeepAgent 状态写回 Session，失败为保存类运行错误；后者读取 Session 中的默认窗口 |
| `entries.redact_arguments` | 修改 | 确认事件与 PA-15 摘要 | 不再截断，长度由调用方限制（PA-15 截取 500 字符，确认事件按 D-13） |
| `entries._output_id` | 删除 | — | 由 `candidate_output_id` 替代 |

### 5.3 接口定义与消息契约

**事件负载（[events.py](../../../../../../openjiuwen/harness/persistent_agent/schema/events.py)，修改，需与服务端同步）：**

| 字段 | 类型、必填与默认值 | 约束 | 语义 |
| --- | --- | --- | --- |
| `OutputPayload.file_ref` | `Identifier \| None` | 文件方式必填，格式 `sha256:<64 位小写十六进制>` | 收尾时的内容摘要 |
| `OutputPayload.file_path`（新增） | `str \| None` | 文件方式必填；逻辑相对 POSIX 路径，最多 1024 字符，不含绝对路径、`..` 与控制字符；message 不得携带 | 服务端读取位置与展示文件名 |
| `OutputPayload.file_size`（新增） | `int \| None` | 文件方式必填，非负整数；message 不得携带。Schema 不固化大小上限，上限是运行时配置（Q-04） | 实际读取的字节数，服务端核对 |
| `OutputPayload.text` | `Text \| None` | message 必填；文件方式为可选说明，最多 4096 字符 | 正文或随文件公开的说明 |
| `PausedPayload.output_refs`（新增） | `References = ()` | `stopped` 必须为空 | 本次暂停交出的文件候选，顺序即投递顺序 |
| `InterceptedToolCall.arguments_truncated`（新增） | `bool = False` | — | 参数摘要是否被截断 |

`FinalPayload` 不变，`artifact_refs` 仍不用于交接。

**`share_file` 工具：** 参数 `file_path`（必填）、`share_mode`（`upload` / `attachment`，必填）、`caption`（可选，最多 4096 字符）。成功结果为固定格式的 JSON 文本，D-12 只识别此格式：

```json
{"share_file": "registered", "file_path": "reports/q3.md", "share_mode": "upload", "caption": "第三季度报告",
 "note": "已列入本次交付；执行结束时按文件当时的内容交给服务端；登记不等于已发送",
 "receipt": "<32 位十六进制>"}
```

`receipt` 是对 `file_path`、`share_mode`、`caption` 规范 JSON 计算的 SHA-256 前 32 位十六进制，重建登记时重新计算并比对。校验值只是内容校验，不是签名：它能发现保留原校验值、改动了路径、共享方式或说明的结果，但不能证明结果一定来自本工具，也发现不了同时重算校验值的改写（Rail 属于受信的宿主代码）。

没有说明时 `caption` 为 null；空白说明视为没有。失败结果为 `ToolOutput(success=false)`，`data` 只含 `status`：forbidden、unknown、not_found、unavailable（沿用 PA-14）、not_a_file、too_large、invalid_arguments（参数缺失或非法、说明过长、逻辑路径无法写入输出事件）、too_many_files；说明为固定的中文文字，不含宿主路径或宿主诊断，模型可当场改正。工具描述写明：只登记已完成、可以公开的文件；说明文字会公开；目标由程序决定；登记不等于已发送。

**服务端保证（JiuwenSwarm AgentServer，跨仓契约）：** 见第 5.11 节。

### 5.4 配置与能力控制

- **装配：** `PersistentAgentSpec.resolve_parts` 在 `enabled_features` 含 `workspace_read` 时装配 `share_file`，与 `PersistentWorkspaceReadRail` 共用 `context.ports.workspace_access`；不新增能力标记（Q-02）。没有 `workspace_read` 时不装配，模型看不到该工具。
- **文件大小上限：** `PersistentAgentSpec` 新增 `share_file_max_bytes: int`，默认 `32 * 1024 * 1024`，校验为正整数且不超过一个保护性的硬上限（实现时取 1 GiB，防止误配置）。Spec 由服务端发布，Agent 与服务端读到的是同一份有效值；默认值是开发占位，正式值由 Chang Yucong 与服务端对齐后写入发布配置（Q-04）。该字段进入 Spec 指纹。
- **生效时机：** 一次 Execution 内不变；`share_file` 调用时与收尾准备时使用同一有效值。

### 5.5 数据模型与事实归属

| 数据 | 语义与隔离范围 | 权威位置 | 创建、更新与释放 |
| --- | --- | --- | --- |
| 登记表 | 本次 Execution 接受的登记，含确认链重建的登记；用于调用时的合并与上限 | `ExecutionControl.registrations`（内存） | `share_file` 成功时写入；确认恢复时并入确认链的登记；随实例释放；收尾不以它为准 |
| 登记依据 | 窗口中的 `share_file` 调用与结构化结果 | 会话状态记录的窗口 | 原生写入；PA-10 保存；换窗时 PA-11 保留 |
| 交接正文 | `after_invoke` 改写后的实际正文 | 窗口中带 `handoff_text` 标记的用户消息 | 只在正文被改写时由 `_finish` 追加 |
| 结束标记 | 本次结局、交出的候选、未交接原因 | 窗口中 PA-10 的结束标记 | PA-10 保存时生成；本文补充“交出候选”的写法与“未交接原因”字段 |
| 候选与交接版本 | 已交出的候选及文件版本 | 服务端 | 服务端保存 `output.proposed` 时留存 |

结束标记的交接部分：`交出候选：最终回答 N 段、文件 reports/q3.md（upload，out_…）（以结束记录为准）`，没有候选写“无”；整批准备失败时追加 `未交接原因：<逻辑路径>: <类别>; …`（与暂停事件的 detail 相同）。交接正文消息的内容为 `【实际交出的最终回答】` 换行后接正文，只在它与本 Execution 最后一条原生回复不同时追加，整批准备失败时同样追加。等待确认时 PA-10 不写结束标记，失败原因只在暂停事件中（见 Q-01）。

### 5.6 状态机与生命周期

```mermaid
stateDiagram-v2
    [*] --> 已登记: share_file 成功
    已登记 --> 已登记: 重复登记（更新说明）
    已登记 --> 已准备: 收尾，结局允许交接，整批准备成功
    已登记 --> 未交接: 停止或取消，或整批准备失败
    已准备 --> 已交出: output.proposed 记账
    已交出 --> 已引用: 结束事件落盘
    已交出 --> 已交出: 结束事件失败后补交（D-07）
    已引用 --> [*]: 服务端投递
    未交接 --> 已登记: 同一确认链的后续结束重建（Q-01）
    未交接 --> [*]: Agent 决定不再交出
```

“已交出”但结束事件最终未落盘的候选不会被投递（服务端只投递被已落盘结束记录引用的候选）。

### 5.7 正常执行流程

1. 原生调用退出，按 PA-05 锁定结局（S-01）。
2. 结局为 `completed` 时取实际交接正文（含 `after_invoke` 改写）；启用 `workspace_read` 时同步实时窗口，从最终窗口当前确认链内的有效 `share_file` 结果重建登记（HI-8）。
3. 按 D-03 决定本次批次的组成，调用 `prepare_batch`：回答分段（D-09）；每个文件重新取得读授权、解析路径、读取并计算摘要与大小；派生身份（D-08）；核对引用数与每个事件的容量。
4. 准备成功：`hand_off` 依次记账候选，回答各段在前，文件按登记顺序在后。准备失败：一项也不交，按 D-11 调整结局与 `detail`。
5. 正文被改写时在窗口追加 `handoff_text` 消息；整理窗口，保存会话状态记录（结束标记含交接摘要与未交接原因）。
6. `emit_ending` 记账 paused / final，`output_refs` 为本次交出的全部候选，顺序即投递顺序。
7. 清理资源。

### 5.8 异常、中断与重试处理

- **准备失败（D-11）：** 不产生任何候选事件；`completed` 改为 `paused(error)`，其他结局保留并补充 `detail`。失败类别：forbidden（授权拒绝或路径越界）、unknown（授权未知或身份不符）、not_found、not_a_file、unavailable（读取失败）、too_large（超出大小上限）、answer_unsplittable（回答会切出只含空白的段）、too_many_outputs（引用数超过 128）。文件候选的路径与说明长度有界，不会单独超出事件容量。
- **候选记账失败：** 普通事件，只记诊断；是否已保存由结束事件的结果判断。
- **结束记账失败（D-07）：** 按原事件补交被引用的候选一次，再按原事件重试结束事件一次；仍失败登记致命错误，入口抛运行异常，由服务端按续做规则处理。
- **会话状态记录保存失败：** 沿用 PA-10：不记结束事件。此时候选已交出但未被任何落盘的结束记录引用，服务端不投递。
- **停止与取消：** 锁定前被接受的停止或取消不交接，登记依据仍在窗口中；锁定后的停止或取消不被接受（S-01）。
- **崩溃：** 已交出但未被引用的候选不投递；续做由 Agent 按续做规则决定是否再次交出，相同成果身份相同，服务端去重。

### 5.9 并发与一致性

同一 Session 同一时间只有一个执行者。收尾计算摘要后、服务端读取前，同一 Agent 的其他 Session 可能修改同一个公共文件，服务端核对摘要不符时按候选未保存处理，结束事件失败，进入 D-07 的补交与重试；仍不符则抛运行异常转入续做。把要交出的文件放在本 Session 的私有目录可以避免这一窗口。身份派生只依赖内容与发送信息，不依赖时间或序号，重复派生结果一致。

### 5.10 持久化与恢复

- 登记表只在内存中；恢复依据是窗口中的登记依据、交接正文与结束标记（D-11、D-12）。
- 确认恢复：按 Q-01 把同一确认链的有效登记计入调用时的上限；收尾时最终窗口本身包含这条确认链，按 HI-8 准备。
- 停止后明确继续、崩溃续做、非确认暂停后继续：Agent 依据窗口和执行日志决定是否重新登记，程序不自动纳入旧登记。
- 换窗（PA-11）：新窗须保留当前确认链中尚未交出的登记依据，否则重建与 Agent 查询都会缺项。

### 5.11 专项设计

**安全与授权边界：文件检查分层。** 复用 PA-14 的授权层与路径层，不复制实现；PA-14 不探测目标文件本身，文件内容层由本特性补充：


- 不复用 PA-14 的 `ReadFileTool` 包装：它面向文本阅读，有 256 KB、2000 行等限制并改写渲染结果，不能用于计算整个文件的摘要。不复用 `observe_version`：它是 stat 元数据哈希（R-04）。
- 失败结果沿用 PA-14 的安全错误类别（`forbidden`、`unknown`、`not_found`、`unavailable`），新增 `not_a_file`、`too_large`；返回给模型的说明不含宿主路径或宿主诊断。收尾准备失败时 `detail` 写逻辑路径与类别。
- 剩余风险与 PA-14 相同：真实路径核对与打开之间，中间目录可能被替换为符号链接；末级符号链接由不跟随打开防住，打开后的设备号与 inode 核对能发现目标被替换。服务端按逻辑路径读取时自行做授权与核对（第 5.11 节服务端保证第 1 条）。
- **有效回执：** 收尾时只认最终窗口中的有效结果（HI-8）。宿主 Rail 在调用后阻断或改写结果（包括保留固定格式、只改内容的改写）、PA-10 因后续处理未完成换成说明、补位与中断结果都不算登记成功；调用时写入内存登记表不等于最终有效。校验值只是内容校验，不是签名：它能发现保留原校验值、改动了路径、共享方式或说明的结果，但不能证明结果一定来自本工具，也发现不了同时重算校验值的改写（Rail 属于受信的宿主代码）；宿主要阻止登记，仍应按 PA-10 的宿主约定把结果替换为说明。
- 读授权不代表允许公开：是否能发送到目标群由服务端的发送检查决定（Q-02）。
- 最终回答与文件说明是公开内容；程序只保证其他内容不会被当作候选，内容本身由服务端的发送检查把关。
- 候选与确认摘要不携带宿主诊断；确认摘要沿用敏感键名脱敏。

**跨仓 / 宿主保证（JiuwenSwarm AgentServer）：**

1. 保存 `output.proposed` 时保存完整候选；文件候选按逻辑路径读取，核对大小与摘要后留存不可变版本，作为“已可靠保存”的一部分，不符视为候选未保存。
2. `execution.paused` 与 `execution.final` 在记账成功前确认 `output_refs` 引用的候选已可靠保存；缺失或不符时抛异常，且结束事件本身不落盘。
3. 重交按 `event_id` 去重；同一 `output_id` 只接受一份内容，内容不同视为冲突。
4. 只投递被已落盘结束记录引用的候选，按 `output_refs` 顺序；未被引用的候选不投递，重启后也不补发。
5. 投递按 `output_id + target_ref + share_mode` 去重；失败只用已留存的版本重试发送，不重开 Execution；无法投递时告知发起人。
6. 发布给 Persistent Agent 的工具中不包含绕过本出口直接发送或上传的工具。
7. 确认卡片在 `arguments_truncated=true` 时提示摘要已截断；批准按交互 ID 关联完整调用。

## 6. 影响面与实施设计

### 6.1 修改点与实施顺序

| 实施项 | 模块 / 文件或符号 | 修改内容与责任 | 必要前置 / 独立验证产物 |
| --- | --- | --- | --- |
| I-01 | [events.py](../../../../../../openjiuwen/harness/persistent_agent/schema/events.py) | `OutputPayload` 新字段与校验；`PausedPayload.output_refs`；`InterceptedToolCall.arguments_truncated` | 服务端确认字段；PA-08-V-03、V-05、V-12 |
| I-02 | [emitter.py](../../../../../../openjiuwen/harness/persistent_agent/execution/emitter.py)、[participation.py](../../../../../../openjiuwen/harness/persistent_agent/execution/participation.py) | 提取按任意负载分段的函数（固定最坏情况信封）；新增 `emit_ending`；群参与判断的 4 处结束事件改用 `emit_ending`（2026-10-15） | 无；PA-08-V-07、V-09 |
| I-03 | `execution/handoff.py`（新增） | 身份派生、分段、重建、整批准备、文件读取与摘要（`read_for_handoff`）、交出 | I-01、I-02；PA-08-V-06、V-08～V-11、V-16 |
| I-04 | `execution/share_file.py`（新增）、[spec.py](../../../../../../openjiuwen/harness/persistent_agent/schema/spec.py)、[control.py](../../../../../../openjiuwen/harness/persistent_agent/execution/control.py) | 工具、登记表、文件防护登记；启用 `workspace_read` 时装配；Spec 新增 `share_file_max_bytes`；确认恢复入口在原生恢复前重建登记 | PA-08-V-03、V-11 |
| I-05 | [entries.py](../../../../../../openjiuwen/harness/persistent_agent/execution/entries.py) `_finish`、`redact_arguments`、`_intercepted_call` | 改为调用交接模块，收尾前同步窗口并以最终窗口确定有效登记；删除 `_output_id`、`_CAPACITY_DETAIL` 与超限暂停分支；确认摘要预算 | I-01～I-04；PA-08-V-01～V-07、V-12、V-13 |
| I-06 | [effect_policy.py](../../../../../../openjiuwen/harness/persistent_agent/tools/effect_policy.py) | 名单加入 `share_file`，注释写明分类依据（Q-03） | PA-08-V-03 |
| I-07 | [integration.py](../../../../../../openjiuwen/harness/persistent_agent/schema/integration.py)、[session_record.py](../../../../../../openjiuwen/harness/persistent_agent/schema/session_record.py)、[session_state.py](../../../../../../openjiuwen/harness/persistent_agent/execution/session_state.py) | 删除 `ExecutionEnding.pending_answer`，增加交接摘要字段；删除 `RecordEnding.pending_answer` 及其读取与写出逻辑，记录版本保持 1，带该键的记录按严格模型拒绝（第 7 节）；结束标记交接摘要与未交接原因，`handoff_text` 消息；删除覆盖日志 | PA-08-V-10、V-14 |
| I-08 | 测试 | 新增 `test_handoff.py`、`test_share_file.py`；更新 `test_entries.py`、`test_emitter.py`、`test_protocol.py`、`test_session_state.py`、`test_effect_policy.py` | I-01～I-07 |

提交按 harness 约定拆成 `feat(harness)` → `test(harness)` → `docs(harness)` 三个连续提交。

### 6.2 文档同步

- spec：[S_02](../../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_02_events-and-result-handoff.md) 的候选字段、暂停引用、身份派生、分段、补交与服务端保证；[S_01](../../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_01_public-api-and-execution.md) 中“最终答案超限改判 `paused(error)`、放入 `pending_answer`”改为分段交出；[S_03](../../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_03_context-and-windows.md) 结束信息不再携带未交接答案、结束标记的交接摘要与 `handoff_text`；[S_04](../../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_04_tools-and-workspace.md) 增加 `share_file`。
- 架构：§6.2（暂停事件引用候选及其保证）、§6.3（超长回答分段、文件交接）、§4.7（`share_file` 登记）、§6.2.2 事件表、变更记录。开发者已于 2026-10-14 确认方向，按确认后的方案修改。
- 开发计划：PA-08 状态与验收文字（“拆成多条候选或转为文件交接在本项确定”改为分段方案）；PA-09（确认卡片显示截断标记）；PA-10（`pending_answer` 退出）；PA-11（换窗保留登记依据）；PA-15（名单加入 `share_file`）；PA-17、PA-18（日志保留候选及引用情况，续做时由 Agent 决定是否重新交出）。
- 其他入口：[F_05](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_05_execution-entries.md) 已知遗留中的超长回答一条指向本文；[F_17](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_17_session-state-record.md) D-08 标为由本文解决。

### 8.1 验证设计与通过条件

回归：PA 包、`tests/unit_tests/harness` 与 `tests/unit_tests/core/session`；改动文件的 Ruff 与类型检查。

