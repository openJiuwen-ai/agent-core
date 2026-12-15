# 看板巡视：忙时只记意图、空闲再渲染设计方案

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-09 |
| 状态 | 实现中 |
| 范围 | `openjiuwen/agent_teams/agent/coordination/handlers/task_board.py`、`agent/stream_controller.py`、`agent/team_agent.py`、相关单测；续写 `F_69` / `F_71` |
| 关联 spec | `S_03_coordination-protocol.md`（看板巡视 / TaskBoardHandler）；行为约束交叉 `F_69`、`F_71` |
| 关联现场 | 修复前会话 `officeclaw_1a25574089e_7b9a0103a445`（考研英语）、`officeclaw_1a254b9877d_4ca5168c906f`（营销）等；报告「过时调查」问题 |
| 确认 | 2026-12-09 用户确认落地（不做静默自动收束；本特性仅看板延期巡视） |

## 1. 设计定位与阅读说明

本文解决 teammate **任务板巡视（board survey）过时送达** 的剩余缺口：在已落地的「启动即时投递 + 邮箱去重 + blocked 排除 + claim/complete 闸门」之上，把忙时「直接跳过」改成「只记意图、空闲后重新查板再投」。

阅读顺序：§2 问题与目标 → §4 取舍 → §5 详细设计 → §7 验收。开发落地后由 `jw-dev` 把实现偏差与验证结果补进文末，不另建文档。

## 2. 背景、目标与范围

### 2.1 背景与问题

**已核实事实（修复前现场）**

1. `_nudge_idle_agent` 在事件到达时立刻 `list_tasks` + `render_task_line`，再以 `use_steer=False` 把**已写死的正文**排进 follow-up。
2. 成员长轮工作结束后才读到该输入；此时任务状态常已变化，快照仍显示 `[pending]`。
3. 考研英语会话中成员 reasoning 明确写出 *board notification is stale*，并出现多次 `already claimed`；营销会话同类叠加更重。
4. F_71 的 `drop_superseded_snapshots` 只丢掉**同批更旧的整条快照**，不能把「已渲染但未送达」的那一条刷新成当前板面。

**当前候选分支（`fix/debate-explicit-invite`）已做**

| 层 | 行为 | 评价 |
|---|---|---|
| 启动巡视 | `on_initial_task_poll` 改 `use_steer=True` | 治主因：启动调查与派单同轮，内容永不过时 |
| 邮箱去重 | 派单消息已点名的 task 不再进启动切片 | 减冗余，fail-open |
| blocked 排除 | teammate 切片 `status != "blocked"` | 与 F_69 决策 6 对齐 |
| 忙时处理 | teammate 忙则**直接 return，不投递** | 消灭过时快照，但可能**丢掉** UNBLOCKED/CREATED 通知 |
| claim/complete | 终态文案 + 幂等闸门 | 挡住二次伤害，不恢复漏通知 |

**本方案要补的缺口**

忙时 skip 的注释声称「下次 board event / poll tick / stale sweep 会补上」，但：

- `POLL_TASK` 里对 `_nudge_idle_agent(from_poll=True)` 的调用在 F_69 起已是死代码；
- teammate 不对 `TASK_COMPLETED` 做看板 nudge；
- stale-claim 只覆盖**名下**停滞任务，且默认约 10 分钟；
- `Call view_task now` 只提示**刚完成任务的那名成员**，救不了当时正忙、任务已解锁的其他人。

### 2.2 目标与关键场景

| 场景 / 触发条件 | 当前行为（含 busy-skip） | 目标行为 |
|---|---|---|
| 启动 + 派单消息已点名 task | 去重后可空片静默；否则 steer 进首轮 | **不变** |
| teammate **空闲**收到 CREATED/UNBLOCKED/RELEASED | 立即渲染并 `use_steer=False` 投递 | **不变**（立刻新鲜投递） |
| teammate **忙碌**收到上述事件 | 直接跳过，可能永久无巡视 | 只置位「待补巡视」；**不**入队旧快照 |
| 该成员本轮结束 → READY/IDLE | 无系统级补投（除非另有事件） | **重新** `list_tasks`、按现行切片规则渲染；有可处理任务则投递一次；空片静默并清旗 |
| 忙碌期间连续多个 board 事件 | 多次 skip | 旗标保持为真即可（合并为一次补投） |
| 补投时任务已被别人领走 / 已完成 | （旧队列会投谎言） | 空片或无可处理项 → **不投** |
| Leader 忙碌时 board 事件 | 仍可排队投递（现有豁免） | **不变**（Leader 可 `view_task` 自核，本方案不改 Leader 路径） |

### 2.3 本次范围与非目标

**包含**

- Teammate 事件驱动看板巡视的忙时语义：skip → pending + idle 补投。
- Idle 边沿触发点（优先挂现有 `StreamController._on_idle_settled`）。
- 单测：忙时置位、空闲补投新鲜切片、空片不投、多事件合并一次、Leader 路径不受影响。
- 文档：本文 + 续写 F_69/F_71；修正「poll tick 会补上」的错误叙述；`handlers/AGENTS.md` 巡视段同步。

**不包含**

- 思辨 `debate_invite` / `final_report` 收束（另案）。
- 改 claim/complete 文案不对称（可另跟 P3）。
- 复活「每个 POLL_TASK 都全量巡视」（F_69 明确拒绝）。
- 启动路径再改回 `use_steer=False`。
- 跨进程持久化 pending 旗（进程内即可；成员挂了靠 F_69 首启巡视 / stale）。

### 2.4 术语

| 术语 | 含义 |
|---|---|
| 看板巡视 / board survey | `_nudge_idle_agent` 投递的 `<team-event kind="task-board">…` |
| 切片 | teammate：非 blocked 且（pending 无主 或 assignee=自己）；leader：全部未完成 |
| 意图 / pending 旗 | 「空闲后需要再巡视一次」的布尔记账，**不含**任务正文 |
| Idle 边沿 | Harness `RUNNING→IDLE`，成员 `BUSY→READY`，现有 `_on_idle_settled` |

## 3. 设计约束、假设与待决问题

**已确认约束**

- F_71 维度 3：中途巡视不得 `use_steer=True` 打断推理（启动巡视的 steer 例外已在分支落地，保持）。
- F_69：不把全量巡视挂回周期 `POLL_TASK`；blocked 不算可处理；启动巡视与邮箱对称。
- S_03：teammate 仅对扩大 claimable 池的事件 nudge；Leader 每事件看全板。
- 板面权威在任务 DB；巡视正文只是派生投影，必须可在投递前重算。

**假设**

- `_on_idle_settled` 在每次真正进入可接收 follow-up 的空闲时都会走到（与现网 mailbox wake / completion poll 同一边沿）。若不成立，需改挂点（见待决）。
- Pending 旗进程内足够：成员 crash 后由首启巡视与 stale-claim 兜底，与今日 skip 相比不更差。

**待决（不阻塞草稿评审）**

1. Idle 触发用「StreamController 回调」还是「enqueue 专用 InnerEvent」——推荐回调直调 handler flush（延迟更低）；若希望严格走 EventBus，可改为 inner event。
2. 邮箱去重词边界加固是否同提交——建议同提交做最小加固（`P3`），不单独立项。

## 4. 总体方案与设计取舍

### 4.1 方案概览

**一句话**：忙的时候只在本子上记「回头看一眼板」；空下来再去查现在的板，有活再通知，没活就闭嘴。

```mermaid
flowchart TD
  E[Board event CREATED/UNBLOCKED/RELEASED] --> Idle{teammate idle?}
  Idle -->|yes| R1[list_tasks + render + deliver use_steer=False]
  Idle -->|no| Flag[pending_board_survey = true]
  Flag --> Wait[本轮继续工作]
  Wait --> Ready[Harness IDLE / _on_idle_settled]
  Ready --> Check{pending == true?}
  Check -->|no| Done[noop]
  Check -->|yes| Clear[pending = false]
  Clear --> R2[list_tasks + 现行切片 + render]
  R2 --> Empty{切片空?}
  Empty -->|yes| Silent[静默]
  Empty -->|no| Deliver[deliver_input use_steer=False]
```

启动路径、邮箱去重、blocked 过滤、Leader 路径保持分支现状。

### 4.2 关键决策

#### D-01 入队意图，不入队快照

- **选择**：忙时禁止把已渲染的 task-board 正文写入 follow-up；只置 `pending_board_survey`。
- **依据**：过时的本质是「渲染时刻 ≪ 阅读时刻」；现场已证明预渲染正文会变成谎言。
- **代价**：空闲前依赖旗标；进程重启丢失旗标（可接受）。
- **体现**：§5.2；验收 V-01/V-02。

#### D-02 在现有 idle 边沿补投一次新鲜巡视

- **选择**：挂 `StreamController._on_idle_settled`（或经 TeamAgent 注入的对称回调），调用 `TaskBoardHandler.flush_pending_board_survey()`。
- **依据**：该边沿已用于 mailbox wake 与 leader completion poll，语义就是「轮链结束、可接收新输入」。
- **代价**：多一次可能的 list_tasks；空片立即返回，成本低。
- **体现**：§5.3；验收 V-03。

#### D-03 多事件合并为一次补投

- **选择**：旗标布尔即可，不累计次数、不按 task_id 记账。
- **依据**：巡视是全量切片投影，一次重算覆盖期间所有变更；与 F_71「只留最新快照」同构，且更干净。
- **体现**：验收 V-04。

#### D-04 不复活周期全量 poll 巡视

- **选择**：`POLL_TASK` 仍不做无条件 `_nudge_idle_agent`。可选：**仅当 pending 为真且 idle** 时在 poll 里 flush 一次，作为边沿回调的兜底；默认实现可不加，先靠 idle 边沿。
- **依据**：F_69 拒绝「每 30s 重扫没变的板」。
- **体现**：§5.4。

### 4.3 替代方案与排除理由

| 候选 | 差异 | 拒绝/暂缓原因 | 何时重评 |
|---|---|---|---|
| R-01 保持 busy-skip | 实现已在分支 | 漏通知；注释中的补投路径不实 | 若产品接受「只靠 view_task 交接」并改文档 |
| R-02 恢复预渲染入队 | 回到 F_71 形 | 现场已证会过时 | 否 |
| R-03 follow-up 懒 token（admit 时渲染） | 更贴队列模型 | 要改输入批处理 / rail admit，面比 D-02 大 | 若出现「idle 边沿不够、必须进同一批 follow-up」 |
| R-04 忙时 use_steer 强塞新鲜板 | 即时 | 直接违反 F_71 维度 3 | 否 |
| R-05 按 task_id 记 pending 集合 | 更细 | 全量切片一次重算已够；集合增加 GC 复杂度 | 出现「只想唤醒特定任务且切片过大」时 |

## 5. 详细设计

### 5.1 模块责任与不变量

| 模块 | 责任 |
|---|---|
| `TaskBoardHandler` | 拥有 `pending_board_survey`；忙时置位；`flush_*` 重算并投递；启动/空闲即时路径不变 |
| `StreamController` / `TeamAgent` | Idle 边沿调用 flush 回调（不解析任务、不渲染） |
| 任务 DB | 板面权威；flush 时只读 |
| `TeamPolicyRail` / `drop_superseded_snapshots` | 仍可作用于**已入队**的 task-board；本方案减少忙时入队，不依赖它修过时 |

**不变量（本特性）**

1. **I-1** Teammate 不得在 `is_agent_running()` 时投递**预渲染**的 task-board 正文（启动 `use_steer=True` 路径除外——启动时调查与首轮同时发生，不属于「忙时排队」类）。
2. **I-2** `pending_board_survey=true` 且成员进入 idle 后，必须尝试恰好一次 flush（成功投递或空片静默后清旗）；清旗在 list/render 之前或之后需保证不丢：推荐 **先清旗再 list**（若 list 失败可再置回，避免死循环则限制重试）。
3. **I-3** Flush 使用与即时 nudge **同一套切片规则**（含 blocked 排除；启动专用 `exclude_task_ids` 仅用于 `on_initial_task_poll`）。
4. **I-4** Leader 行为相对本特性前后一致。

### 5.2 TaskBoardHandler

**状态（实例字段，进程内）**

```text
_pending_board_survey: bool = False
```

**`_nudge_idle_agent`（teammate + 非 use_steer 分支）改写要点**

```text
IF role != LEADER AND not use_steer AND is_agent_running():
    self._pending_board_survey = True
    log debug: defer board survey until idle
    return
# else: 现有 list/render/deliver
```

**新增 `async def flush_pending_board_survey(self) -> None`**

```text
IF not self._pending_board_survey:
    return
IF is_agent_running():          # 极端：又被拉起
    return                      # 旗保持 true，等下次 idle
self._pending_board_survey = False
await self._nudge_idle_agent(member_name)   # 走空闲分支，新鲜渲染
```

注意：flush 调用 `_nudge_idle_agent` 时若因竞态又变 busy，应再次置 pending（由 `_nudge_idle_agent` 忙分支负责），避免丢旗。

**推荐清旗顺序（防重入）**

1. 若 `not pending: return`
2. 若 `running: return`（保留 pending）
3. `pending = False`
4. 调用内部 `_deliver_board_survey_now(...)`（把「算切片 + deliver」从 nudge 抽出，或让 nudge 在空闲路径执行）
5. 若 4 抛错：`pending = True` 并打 warning（可选；也可 fail-open 依赖下次事件）

### 5.3 Idle 边沿接线

现有链路：

```text
HarnessState.IDLE
  → StreamController._map_state
  → _on_idle_settled
  →（已有）wake_mailbox / request_completion_poll
```

**增量**：构造 `StreamController` 时增加可选回调，例如：

```text
on_idle_board_survey_callback: Callable[[], Awaitable[None]] | None
```

由 `TeamAgent` 注入：`lambda: coordination.task_board_handler.flush_pending_board_survey()`（具体命名随现有 dispatcher/host 结构对齐）。

在 `_on_idle_settled` 中，于 mailbox wake 之后（或之前，顺序不敏感）`await` 该回调。Teammate / Leader 均可挂；Leader 的 pending 恒为 false 则 no-op。

**不**把 flush 塞进仅 Leader 的 `_request_completion_poll`。

### 5.4 与启动巡视、去重的关系

| 路径 | pending 旗 | 投递 |
|---|---|---|
| `on_initial_task_poll` | 不使用 | `use_steer=True` + 邮箱 exclude（保持） |
| 空闲事件 nudge | 不置位 | 立即投递 |
| 忙碌事件 nudge | 置位 | 不投递 |
| idle flush | 消费旗 | 立即投递（若有切片） |

启动巡视仍可能与首轮并行，不属于本特性改动面。

**邮箱去重（建议同提交的微小加固）**

将 `task_id in content` 改为词边界匹配（例如正则 `(^|[^A-Za-z0-9_-]){re.escape(task_id)}([^A-Za-z0-9_-]|$)`），避免 `T1` 误匹配 `T10`。失败仍 fail-open。

### 5.5 并发与竞态

| 窗口 | 处理 |
|---|---|
| flush 中再次收到 board 事件且变 busy | nudge 忙分支再置 pending |
| 连续 idle 回调 | pending 已 false → 第二次 flush no-op |
| 空片 | 已清旗；若之后又有事件，空闲会即时投，忙碌会再置旗 |

### 5.6 可观测性

- Debug：`defer board survey until idle`（置位）
- Debug/info：`flush pending board survey`（投递或空片）
- 不新增用户可见文案。

## 6. 影响面与实施设计

### 6.1 代码改动清单

| 文件 | 变更 |
|---|---|
| `handlers/task_board.py` | pending 旗、忙时置位、`flush_pending_board_survey`；修正误导注释 |
| `stream_controller.py` + `team_agent.py`（装配点） | idle 回调注入与调用 |
| `handlers/AGENTS.md` | 巡视段改写 busy 语义 |
| `docs/features/F_69_*.md` / `F_71_*.md` | 修订节：busy-skip → lazy flush；删除 poll-tick 补投假说 |
| `docs/specs/S_03_*.md` | 若巡视不变量有文字承诺，补一句「忙时延期至 idle 再渲染」 |
| `tests/.../test_mode_handlers.py` | 替换/扩展 busy-skip 用例 |

### 6.2 建议实现顺序

1. Handler 旗标 + flush + 单测（用 FakeHost 模拟 running→idle 调 flush）。
2. 接线 `_on_idle_settled`。
3. 文档与注释。
4. （可选）邮箱去重词边界。

### 6.3 兼容与迁移

- 无持久化格式变更；无公共 API 变更。
- 旧会话无状态需迁。
- 相对当前 busy-skip 分支：行为 strictly 更强（少漏通知），对「已依赖 skip 少吵」的场景可能多一次空闲巡视——这是期望。

## 7. 验证设计与通过条件

| ID | 场景 | 预期 |
|---|---|---|
| F85-V-01 | teammate running=True，投 UNBLOCKED | 无 deliver；`pending=True` |
| F85-V-02 | 接 V-01，调 flush（模拟 idle） | 一次 deliver，正文含当前状态；`pending=False` |
| F85-V-03 | 忙时 UNBLOCKED 后任务被完成再 flush | 空片不投或切片无该终态任务 |
| F85-V-04 | 忙时连续两次 CREATED | pending 仍 True；一次 flush 只一次 deliver |
| F85-V-05 | running=False 直接 UNBLOCKED | 立即 deliver；pending 仍 False |
| F85-V-06 | Leader running=True 收 board 事件 | 行为与改前一致（仍可投） |
| F85-V-07 | 启动 survey steer + 去重 | 既有用例仍过 |

**现场回归（手工）**：用 exam-prep / marketing 同类并行依赖图；忙碌解锁后成员空闲应看到**一次**新鲜板，且不应再出现「已完成任务的 pending 巡视 → already claimed」链条。

设计阶段不预置通过结论；开发后把命令、SHA、结果写入本文后部。

## 8. 设计风险与已知限制

1. Idle 边沿若在某些 pause/abort 路径不触发，pending 可能多留一会儿——下一次成功 IDLE 或新的空闲事件 nudge 仍可收敛；若验证发现漏边沿，加 poll 兜底（仅 pending 时）。
2. Flush 与「complete 返回 Call view_task」可能紧挨着各触发一次读板——可接受；若嫌吵，后续可对极短窗口去重（非本方案必须）。
3. 不解决模型拒不 `view_task` / 拒不 claim 的合规问题。

## 9. 日期评审与设计修订

| 日期 | 说明 |
|---|---|
| 2026-12-09 | 初稿：基于检视 P2 与修复前会话证据；状态=草稿，待确认 |
| 2026-12-09 | 用户确认实现：busy → pending 旗 + `_on_idle_settled` flush；不做思辨静默自动收束 |

## 10. 开发落地（2026-12-09）

### 实际做法

- `TaskBoardHandler._pending_board_survey`：teammate 忙时 board 事件置位，不入队预渲染正文。
- `flush_pending_board_survey()`：idle 边沿清旗并 `_nudge_idle_agent` 重算切片。
- `StreamController._on_idle_settled` **只调度** `_idle_followup_task`（与 interrupt drain 同纪律）：task 内先 `flush` 再 completion poll。禁止在 supervisor `on_state(IDLE)` 回调里 `await harness.send`，否则 supervisor 无法处理自己的 `_CmdSend` ack → 永久死锁（2026-12-09 两场 product-design 静默/cancel/`STOPPING` 现场）。
- stop/cancel 路径 `_detach_idle_followup_task`，避免拆机时 flush 再 `send`。
- 邮箱去重改为词边界匹配（同批顺手）。

### 验证

见 `test_board_event_survey_deferred_for_busy_member_then_flushed_on_idle`、coalesce 用例，以及 `test_idle_settle_schedules_board_flush_off_supervisor_path` / `test_idle_followup_skips_when_no_longer_idle` / `test_cancel_detaches_idle_followup_before_abort`。

| 日期 | 说明 |
|---|---|
| 2026-12-09 | 修复：idle flush 延后出 `on_state`，消除 supervisor 重入死锁 |

---

## 附录 A：相对通俗对照（给评审）

| 做法 | 比喻 |
|---|---|
| 旧：预渲染入队 | 忙时拍好照片，空了再给你——照片可能是假的 |
| 现 busy-skip | 忙时不告诉你——你可能不知道有外卖 |
| **本方案** | 忙时只记「有事找你」；空了去厨房看还在不在，在再叫你 |

## 附录 B：与已修层的叠放关系

```text
启动 steer + 邮箱去重 + blocked 过滤     ← 已在 fix/debate-explicit-invite
claim/complete 闸门                     ← 已在同分支（挡二次伤害）
本 F_85：busy → pending → idle 新鲜渲染  ← 补漏通知，且继续禁止过时快照
```
