---
id: D-20261107-1635-swarmflow-interruption-recovery-and-durable-state
title: SwarmFlow 中断恢复与崩溃可恢复状态持久化
slug: swarmflow-interruption-recovery-and-durable-state
status: shipped
stage: archive
reviewers: ["@arch-team"]
created: 2026-06-08
updated: 2026-11-16
version: 1
domain: core
modules:
- swarmflow
legacy_module_refs:
- agent_teams/workflow
tags: [swarmflow, resume, journal, wal, pause-resume, durability]
supersedes: D-20261107-1635-swarmflow-per-run-journal-wal-split
related:
- D-20261107-1635-swarmflow-team-runtime-binding
- D-20261107-1635-swarmflow-runtime-control-intents
- D-20261107-1635-swarmflow-stateful-sessions-and-human
- D-20261107-1635-swarmflow-nested-workflow-and-hardening
- D-20261107-1635-swarmflow-script-enhancement-and-cc-alignment
- D-20261107-1635-swarmflow-dual-layer-budget
- jiuwenswarm/D-20261107-1635-jiuwen-tui-nested-workflow-and-budget-observability
approved-date: 2026-06-08
dev-start-date: 2026-06-08
archived-date: 2026-06-24
implementation:
  status: shipped
  repos:
    - https://gitcode.com/alan_cheng/agent-core
  prs: []
  commits:
    - alan_cheng/agent-core@1b2931f7
    - alan_cheng/agent-core@98933714
    - alan_cheng/agent-core@e1b52995
    - alan_cheng/agent-core@cf0e03e8
    - alan_cheng/agent-core@9918631e
    - alan_cheng/agent-core@1dff1518
    - alan_cheng/agent-core@560ef403
    - alan_cheng/agent-core@ba174b5c
    - alan_cheng/agent-core@84c4de45
    - alan_cheng/agent-core@5cc225f9
    - alan_cheng/agent-core@89255dc3
    - alan_cheng/agent-core@dcdd88fc
    - alan_cheng/agent-core@0126007c
author: '@alan_cheng'
author_note: 由历史 owner 字段原值迁移
type: D
files: []
legacy_related:
- SDD-0002
- SDD-0004
- SDD-0005
legacy_id: SDD-0003
legacy_path: .agents/agent-docs/feature-designs/archive/SDD-0003-swarmflow-interruption-recovery-and-durable-state/design.md
renamed_at: '2026-11-07T16:35:37+08:00'
id_time_basis: normalization
path_topic: swarmflow-durable-run-recovery
path_date: "2026-06-08"
path_date_note: "原稿 .agents/agent-docs/designs/archive/SDD-0003-swarmflow-interruption-recovery-and-durable-state/design.md（Git blob 2351f9a7130aec451bd56ea5b67721d258cdf76b）的 created。"
---

# SwarmFlow 中断恢复与崩溃可恢复状态持久化

## 1. 背景与问题 (Why)

SwarmFlow 工作流里每个 `agent()` 调用往往是一次昂贵的 LLM 调用。一个有十几个 agent、跑几分钟的
工作流，如果中途出事就得从头再跑一遍，既慢又烧钱。所以引擎很早就有一套**内容寻址缓存**
（journal）的雏形：给每次 agent 调用算一个"位置 + 内容"的指纹，跑完把结果按指纹存下来，再跑同
一个工作流时，指纹没变的调用直接复用缓存、跳过 LLM。

但这套基座在真实使用中暴露了三层缺口，本特性把它们一次补齐，构成"可中断、可恢复、崩溃可续"
的完整能力：

1. **缓存根本没接到生产链路上（缺持久化）。** 引擎暴露了 `resume`（读旧缓存）和 `journal_path`
   （写新缓存）两个入参，但 Leader 调起 swarmflow 的那条链路一路都没传它们。结果：每次都冷启动、
   零命中；跑完不落盘；缓存只是内存里活一次的对象。Leader 跑的 swarmflow 完全不可重放。

2. **就算落盘了也不耐崩溃、不可读、还卡事件循环。** 旧落盘按字符串字典序排，文件里调用顺序和
   脚本执行顺序对不上、没法读；只在跑完一次性写盘，进程中途崩溃则已经算出来的（昂贵）结果全丢；
   写文件不是原子的（崩在写一半会留下半截文件，下次解析半行就抛异常）；而且是同步磁盘 I/O，会
   卡住与其他团队协程共享的事件循环。

3. **没有真正的"暂停/恢复"入口。** 缓存重放能力有了，但外部（operator / TUI）没法在 swarmflow
   跑到一半时喊停（停下、但保住已完成 agent 的成果），也没法之后从断点续跑。

参照 Claude Code 的工作流中断模型——**暂停 = 中止 + 进程级停止，恢复靠缓存重放，被中断的那个
agent 不进缓存、恢复时重跑**——本特性把三层缺口补成一个连贯的故事。

## 2. 目标与非目标

**目标**

- 把缓存接到生产链路：同一 `(团队, 会话, 工作流名)` 再次运行时命中缓存、跳过没变的 agent。
- 缓存按**脚本执行顺序**落盘——既逐行可读如执行流，又字节稳定可 diff。
- 引入 **WAL（预写日志）**：进程中途崩溃也能从 WAL 恢复已完成的调用。
- 落盘**原子**（写临时文件再原子改名）、**异步**（不卡事件循环）。
- 提供真正的 **暂停 / 恢复**：通过一个控制器对象注入，可中断在途 swarmflow 并从断点续跑。

**非目标**

- 不做 `fsync`（防断电 / OS 崩溃）——本期只防进程崩溃。
- 不做缓存的跨 run GC / 保留策略（随删除团队整树清理）。
- 不把单轮 `agent()` worker 改成"可中止"的形态。
- 不在 Runner 上堆 `pause_swarmflow` / `resume_swarmflow` 方法。

## 3. 术语与上下文

| 术语 | 含义 |
|---|---|
| journal | 内容寻址的 agent 调用缓存（JSONL），不是时间日志 |
| call-path 键 | 一条缓存记录的"位置"，编码它在脚本结构里的坐标 |
| 签名 (sig) | 一条记录的"内容指纹"，prompt+选项+schema(+历史) 的 SHA256 |
| WAL | journal 的 sidecar `<journal>.wal`，对新算出的记录即时追加，崩溃恢复用 |
| program order | 由脚本结构（而非完成时序）决定的落盘顺序 |
| abort_event | 引擎层的暂停信号，置位后挡住新 agent、并让在途结果不落盘 |
| finalize | 工作流正常完成时写 journal 快照。现行实现保留 WAL。 |

## 4. 方案设计 (What / How)

### 4.1 总体架构

三层职责严格分离，引擎保持业务无关（不懂团队目录、不依赖团队模块）：

```
控制面 runtime
  BackgroundTaskController
    pause() 三步 / resume() relaunch
        │ pause / resume
        ▼
业务层 workflow/runner.py
  run_swarmflow
    ├─► _resolve_journal_path（算路径 / 建目录）
    │       └─► load_workflow_meta（纯 AST 取 name，不 import 脚本）
    │
    │  resume = journal_path = 同一文件
    ▼
引擎层 workflow/engine（业务无关）
  run_workflow（注入 abort_event / journal_path）
    ├─► Journal：program-order 落盘 + WAL + 原子 / 异步 I/O
    └─► agent() / send 两个 abort checkpoint（入口 gate / pre-journal guard）
```

- **缓存接线在业务层，不污染引擎**：`run_swarmflow` 用 `_resolve_journal_path` 算出路径，把
  `resume` 和 `journal_path` 指向**同一文件**传给引擎；引擎签名零改动。
- **暂停/恢复经一个控制器对象**，attach 到 Leader harness，swarmflow 启动时自注册句柄——不在
  Runner 上堆方法。

### 4.2 数据流与时序

**(a) program order 落盘 + 字节稳定。** 每条记录的键编码它在脚本结构里的坐标，`_program_order`
把键里的整数坐标拍平成一个数值元组（丢掉 `call/par/pipe/wf` 这类种类字符串、跳过 `wf` 段里的
工作流名），按它排序就是 depth-first 的脚本执行序。由于坐标由程序结构决定、与并发完成时序无关，
同一脚本两次跑得到**逐字节相同**的文件，可 diff。

```
键                                    _program_order      落盘行号
[["call",0]]                          [0]                 1
[["pipe",1,0,0],["call",0]]           [1,0,0,0]           2
[["par",4,1],["call",0]]              [4,1,0]             3
[["wf",6,"invite"],["call",0]]        [6,0]  ("invite"跳) 4
```

**(b) 暂停三步（顺序是正确性关键，`BackgroundTaskController.pause`）：**

```mermaid
sequenceDiagram
    participant Ext as 外部(operator/TUI)
    participant Ctl as BackgroundTaskController
    participant Eng as engine(在途agent)
    participant Sess as session harness(独立supervisor)
    participant Task as 顶层swarmflow Task

    Ext->>Ctl: pause()
    Ctl->>Eng: ①set abort_event
    Note over Eng: 在途 agent 走到 pre-journal guard<br/>时 raise，不写 WAL
    Ctl->>Sess: ②backend.abort_sessions()
    Note over Sess: 顶层 cancel 够不到独立 supervisor，<br/>必须在此先完整中止，否则泄漏
    Ctl->>Task: ③cancel(task_id)
    Note over Task: 停在途 run_once worker + 解栈引擎；<br/>finalize 被跳过 → WAL 保留断点前缀
```

**(c) 恢复（`resume` → `relaunch`，绕过 LLM 决策）：**

```mermaid
sequenceDiagram
    participant Ext as 外部
    participant Ctl as BackgroundTaskController
    participant Tool as SwarmflowTool.relaunch
    participant RT as async-tool runtime
    participant RW as run_workflow

    Ext->>Ctl: resume()
    Ctl->>Tool: relaunch(同一inputs, session_id)
    Tool->>Tool: set_session_id(原session) ← 关键(见4.4)
    Tool->>RT: launch_async_tool(新task_id, 同一inputs)
    RT->>RW: 重跑；journal路径由(团队,会话,名)唯一决定
    Note over RW: 命中暂停前完成的 agent，<br/>从断点后继续 live
```

**(d) 崩溃恢复（`Journal.load` 合并 journal + WAL）：** 先读 journal，再用 WAL 覆盖/补全（WAL
较新，last-wins），解析时**容忍尾部半行**（崩在写一半）。所以进程中途崩溃（没机会 finalize）
仍能从 WAL 恢复；journal 缺失/不完整时纯靠 WAL 恢复。

### 4.3 接口与数据模型

**一条 journal 记录（JSONL 每行一条，`workflow/engine/journal.py`）**

```json
{"key":"[[\"call\",0]]","sig":"<sha256>","label":"A","phase":null,
 "kind":"str","result":"...","raw_text":"..."}
```

- `key`：JSON 化的 call-path 元组，编码结构坐标，四种段：`["call",k]` / `["par",k,i]` /
  `["pipe",k,i,s]` / `["wf",k,name]`。
- `sig`：`call_signature` 的指纹——`prompt` + `opts` 里 `label/phase/model` + `schema_json`
  （+ 历史非空时追加历史）的 SHA256。无状态 `agent()` 历史恒空，签名与旧版兼容。

**引擎中断契约**

> **Requirement:** `Runtime.abort_event: asyncio.Event | None`（默认 `None` = 不可暂停，老用法
> 行为完全不变）。`agent()` 与 `AgentSession.send()` 各有两个 checkpoint：**入口 gate**（缓存命中
> 检查后、起 backend 前）挡新调用；**pre-journal guard**（backend 成功返回后、写缓存前）确保在途
> 调用不进 WAL。
> **Requirement:** checkpoint 命中 SHALL raise `WorkflowAborted`，它继承 **`BaseException`**（不是
> `Exception`），从而穿透 `parallel()` / `pipeline()` 分支体里的 `except Exception`，不被吞成
> `None` 再缓存成空结果。

**初版 WAL 写入与删除方案**

| 方法 | 写 journal | 触碰 WAL | 调用时机 |
|---|---|---|---|
| `save(path)` | 原子写（临时文件 + `os.replace`） | 不动 | 可重复调（为未来 mid-run checkpoint 预留） |
| `finalize(path)` | 先 `save` | **校验后删** | 仅工作流正常跑完时（`run_workflow` 在正常返回之后调，异常/取消都跳过） |

> 删 WAL 的校验条件是 `used ⊆ 已落盘 journal`（按 key+sig），**不是** `WAL ⊆ journal`——这样
> 脚本改动后 WAL 里的陈旧条目不会阻塞清理，只要本次 run 实际用到的记录都落盘就删；不一致则保留
> WAL 兜底。

现行 `Journal.finalize()` 调用 `save()` 写入快照并保留 WAL。运行路径选择、共享文件兼容、重放顺序和保留策略集中说明于 [§4.7](#47-journalwal-路径重放与保留)。

**暂停/恢复控制器（`runtime/background_task_controller.py`）**

```python
async def pause(self) -> bool      # 对所有 active 句柄执行三步，移入 _paused
async def resume(self) -> bool     # 对所有 _paused 句柄调 relaunch
def register(handle) / deregister(task_id)   # swarmflow 启动/收尾时自注册
```

引擎与控制器的解耦点是一个回调 `on_backend_ready`：backend 构造完成、引擎启动前同步回调，控制器
据此拿到 backend 引用注册句柄——引擎完全不知道控制器存在。

### 4.4 关键流程

本节的共享 journal 路径记录初版布局。现行文件布局、旧文件兼容读取和 WAL 保留见 [§4.7](#47-journalwal-路径重放与保留)。

- **缓存落盘路径（单一真相源 `paths.py`）**：
  `~/.openjiuwen/.agent_teams/{团队}/sessions/{会话}/workflows/{工作流名}/journal.jsonl`，WAL 为
  同名 `.wal`。路径段经 `_safe_segment` 净化（非 `[A-Za-z0-9_.-]` 折成 `_`、strip 首尾、截断 96
  字符）防目录穿越（`../../etc/passwd` → `etc_passwd`）；会话为空回退 `default`。
- **工作流名必填且轻量获取**：名取自脚本 `META["name"]`，经 `load_workflow_meta` **纯 AST 解析**
  拿到——不 `importlib` 导入脚本、不执行脚本顶层、不留 `sys.modules` 条目；缺名直接报配置错误。
- **恢复必须重置 session_id 上下文**（一个真实踩过的坑）：恢复由控制器协程驱动，它不在 Leader 的
  会话上下文里。而 `launch_async_tool` 内部 `create_task` 会在建 Task 时**拷贝当前上下文**。所以
  `relaunch` 必须在 `launch_async_tool` **之前** `set_session_id(原会话)`，新 Task 才继承到正确的
  会话；之后 `finally` 立刻复位（只影响控制器协程自身）。漏了这步，恢复会解析到空会话 → 用错
  缓存路径（全部重跑）+ 进度事件发到错主题（外部收不到、人机永等到超时）。**此 bug 由真实 LLM
  逐特性点 e2e 抓出**，确定性单测因 stub 了 relaunch 覆盖不到。
- **WAL append 的判定是对象身份**：`use(ks, record)` 里 `if self.prior.get(ks) is not record` 才
  追加 WAL——缓存命中时返回的是 `prior` 里同一个对象（`is` 为真，不重写），未命中才是新对象。
- **暂停信号转取消**：普通暂停由 `SwarmflowTool` 转成 `CancelledError`，async-tool 按静默取消处理。`early_return` 与 `stop` 发布各自的进度并返回提示，见 [§4.6](#46-恢复入口与运行记录)。`finally` 中始终执行 `deregister`。

### 4.5 配置与开关

| 配置 | 默认 / 取值 | 说明 |
|---|---|---|
| `abort_event` | `None` | 不传即"不可暂停"，与改动前行为完全一致 |
| `background_task_controller` | 不传 | 仅外部传入时才可暂停/恢复 |
| WAL append 锁 | `asyncio.Lock` | 串行化并发分支的 WAL 追加，防字节交错 |
| `os.replace`/`unlink` | 同步 | 元数据 syscall（µs 级），aiofiles 不封装、不用 to_thread |
| 预演（MockBackend 预览） | 不落 journal、不传 abort_event | 预演不污染真实缓存、不可被中止 |

### 4.6 恢复入口与运行记录

#### 工具入口与会话内控制

`SwarmflowTool.invoke()` 将参数去除首尾空白后，在 `resume_id` 和 `action` 均非空时进入控制分支，以 `resume_id` 作为 `run_id`，通过当前会话的 `BackgroundTaskController` 处理。缺少控制器或收到不支持的动作时，工具直接返回 `success=false` 和错误信息，未设置 `data.status`。控制器的活动表与暂停表按 `run_id` 存放句柄，控制动作的查找和处理在同一把锁内串行执行。运行开始和退出时的句柄注册、注销由运行路径维护。宿主直接调用控制器时，可传 `None` 处理本动作适用的全部句柄。

- `pause` 处理活动句柄。控制器依次设置 `pause` 中止原因、尝试中止活跃 avatar 会话，再请求取消顶层异步任务。若任务仍在运行，从请求取消后最多再等 30 秒，超时记录警告。控制器把已处理的句柄转入暂停表，保留原始输入和会话。
- `resume` 处理暂停句柄。恢复宿主依次选择原句柄的 launcher（可探测且已终止的宿主跳过，未暴露状态时视为可用）、发起本次恢复的工具（`via`）、当前周期登记的 launcher 槽位。后两项按是否存在选取。找不到候选时保留暂停句柄，本次未派发。选中后用原输入和原 `session_id` 重拉，恢复后的进度归因和结果回灌跟随实际宿主。若 `launcher.relaunch()` 同步抛错，当前控制器只记录日志，仍移除该暂停句柄并计作已派发。
- `stop` 同时查活动表和暂停表。命中活动句柄时以 `stop` 为中止原因执行与暂停相同顺序的中止、取消和有界等待，随后移除活动句柄。命中暂停句柄时只移除进程内的重拉入口。工具在停止已暂停运行或控制器未命中时尝试补发 `WORKFLOW_STOPPED`，事件的 `executor` 是执行本次停止操作的成员。活动运行退出时，后台工具依据中止原因发布停止进度，控制入口跳过补发。

通过入口校验后，工具返回 `data.run_id`、`data.action` 和 `data.status`。控制器报告动作已处理，或 `stop` 成功补发事件时，返回 `success=true` 和 `status="done"`。因此，已清除暂停句柄时，即使补发失败仍可返回 `done`。恢复的 `done` 只表示发起了重拉尝试，封存结果以持久化 `seal` 为准。控制器未处理且没有补发成功时，返回 `success=false` 和 `status="not_found"`，并附可读错误。控制器未命中时，工具可按请求中的 ID 补发停止事件，发布前不检查该 ID 是否有持久化记录。统一控制器和沿用同一工具入口的原设计取舍见[运行态控制意图 D §5.3 控制器寻址](../D_20260815_swarmflow-runtime-control-intents/design.md#53-控制面统一-controller-扩展-stop--按-run_id-寻址方案-a)与[§5.4 工具入口](../D_20260815_swarmflow-runtime-control-intents/design.md#54-leader-自然语言路径swarmflowtoolinvoke-接通-resume_idaction不新建工具)。

宿主组合使用工作流控制器与 Team 的暂停或停止入口时，调用顺序见[Team 生命周期 D §5.5](../D_runtime-lifecycle/design.md#55-成员工作流与运行时收尾)。这里的暂停表只登记按 `run_id` 管理的工作流句柄。

#### 运行身份与持久化

| 入口 | 运行身份与进度信号 |
| --- | --- |
| `resume_id` + `action="resume"` | 控制器使用当前进程暂停表中的输入和原会话，以同一 `run_id` 和新的 `task_id` 派发任务，进度标记为 `relaunch_kind="resume"`。消费端保留已有阶段树并合并进度。没有可派发的暂停句柄时按上文返回控制未命中。 |
| 提供 `resume_id` 和 `script_path` 或内联 `script`，省略 `action` | 走启动入口。未读到 `seal` 时沿用 `run_id`，按调用键、签名和 `run_id` 复用仍匹配的记录，进度标记为 `relaunch_kind="relaunch"`，消费端重建阶段树。冷启动后缺少暂停句柄时，可显式携带脚本源走这条路径。 |
| 全新启动或启动时读到 `seal` | 分配新的 `run_id`，按全新运行发布进度，`relaunch_kind` 为空。守卫按团队、会话、脚本的工作流名和原 `run_id` 查找记录，可读旧共享布局。读取失败时记录调试日志并保留请求的 `resume_id`。 |

进度信号区分控制续跑、同 ID 重跑和新启动。`seal` 是启动守卫判断旧 `run_id` 是否已封存的依据。控制面 `resume` 依赖内存句柄，单独存在的 `pause` 记录不会重建该句柄。

[F_96「决策」第 1、2、4 项](../../../features/agent_teams/F_96_swarmflow-worker-name-stability-and-isolation-sig.md#决策)说明 Worker 的恢复身份。同一 `run_id` 下，保留相同 label 和调用路径键的 Worker 在实际重跑时可定位原有 worktree。缓存命中直接重放记录，跳过后端执行和 worktree 创建。

| 运行结束或中断 | 引擎记录与进度 |
| --- | --- |
| 正常完成 | `seal(completed)`，发布 `WORKFLOW_COMPLETED`。 |
| 正在运行时收到 `stop`，或会话预算耗尽 | `seal(stopped)`，发布 `WORKFLOW_STOPPED`。活跃任务在模型调用中途收到取消、未走到协作中止检查点时，引擎按 `stop` 原因补写 `seal`。 |
| 在协作中止检查点收到暂停或脚本编辑请求 | 写 `pause`，原因分别为 `pause`、`early_return`，工具发布 `WORKFLOW_PAUSED`。若普通暂停的取消先于检查点，工具仍可发出暂停进度。该取消分支只为 `stop` 补写 `seal`。 |
| 单次 workflow 预算耗尽 | `pause(workflow_budget_exhausted)`，发布 `WORKFLOW_FAILED`。允许调整后按原 ID 重跑。 |
| 停止已暂停的运行，或冷启动后无活动句柄 | 工具可发布 `WORKFLOW_STOPPED`，控制器移除可用的暂停句柄。这条路径没有正在收尾的引擎，不写 `seal`。若原有记录未封存，仍可携带原 ID 和脚本源手动重跑。 |

**预算耗尽后的重跑。** 耗尽层级和检查顺序见[双层 Budget D §4.4.1](../D_20260814_swarmflow-dual-layer-budget/design.md#441-入口-gatesession-优先)。

- 仅工作流预算耗尽时，发布 `WORKFLOW_FAILED`，有 WAL 时写 `pause(workflow_budget_exhausted)`。后台工具退出时注销活动句柄，预算耗尽本身不创建控制器暂停句柄。调整脚本后，在相同团队、会话和工作流名下，携带原 `resume_id` 与脚本源并省略 `action`。启动守卫未读到 `seal` 时复用该 ID，只有仍匹配的记录才参与重放。命中记录的重计量由[双层 Budget D §4.4.5](../D_20260814_swarmflow-dual-layer-budget/design.md#445-按-run_id-重放并重建工作流用量)维护。
- 会话预算耗尽时，发布 `WORKFLOW_STOPPED`，有 WAL 时写 `seal(stopped)`。启动守卫读到 `seal` 会抛弃原 `resume_id` 并分配新 ID。新 run 仍需要有余额的会话账本。终态事件与日志记录分别产生，判断原 ID 是否封存以守卫实际读取的 `seal` 为准。

停止已暂停运行时保留原有暂停记录（如果存在）。单独调用控制器清理暂停句柄只调整内存状态，补发停止进度由工具入口负责。

引擎只有在 Journal 持有 WAL 路径时才写这些记录。`_await_terminal_write` 用独立任务写入记录，外层取消延迟到写入结束后再传播。写任务自身被取消时立即传播。记录的路径、重放顺序及快照收尾见 [§4.7](#47-journalwal-路径重放与保留)。

[控制器暂停与恢复](../../../../../openjiuwen/agent_teams/runtime/background_task_controller.py) · [工具入口与进度](../../../../../openjiuwen/agent_teams/workflow/tool_swarmflow.py) · [引擎记录与取消](../../../../../openjiuwen/agent_teams/workflow/engine/runner.py) · [SwarmFlow 运行规约](../../../specs/agent_teams/S_18_swarmflow-engine-and-worker.md)

原宿主操作、恢复路线与树视图停止取舍分别见[SDD-0018 §4.6 的宿主操作对照](../D_20260905_swarmflow-team-lifecycle/design.md#46-操作--team--controller-接口总览)、[SDD-0018 §5.4 的恢复设计沿革](../D_20260905_swarmflow-team-lifecycle/design.md#54-两路恢复的分工session-级票据纯数据vs-盘上账本宿主--当前-cycle-的-launcher)和[SDD-0018 §5.10 的树视图停止取舍](../D_20260905_swarmflow-team-lifecycle/design.md#510-树视图-stop-paused-run--快照标记-stopped否决补-journal-seal)。

### 4.7 Journal/WAL 路径、重放与保留

#### 运行路径与兼容入口

真实执行由 `workflow/runner.py` 依据团队、会话、工作流名（脚本 `META["name"]`）和可选的 `run_id` 选择持久化路径，空会话 ID 使用 `default`。引擎接收快照、WAL 和旧布局种子路径，团队目录编排由上层处理。

| 入口 | 快照与 WAL | 兼容边界 |
| --- | --- | --- |
| `run_swarmflow` 带 `run_id` | `journal-{run_id}.jsonl` 与 `wal/{run_id}.wal` | 每个 run 只写自己的文件。同工作流下的其他 run 使用各自路径。旧 `journal.jsonl` 及其 sidecar 可作为只读种子，保留在原位。 |
| `run_swarmflow` 省略 `run_id` | 共享 `journal.jsonl` 与 `journal.jsonl.wal` | 兼容入口直接读写共享文件，不再另加一层旧布局种子。 |
| `preprocess_swarmflow` | 无持久化路径 | 使用 `MockBackend` 预演，跳过已有 Journal/WAL 的读取和写入。 |

引擎直连调用方传入 `journal_path` 且未传 `wal_path` 时，仍使用 `<journal_path>.wal`。共享文件的只读约束适用于带 `run_id` 的执行。[路径与预演入口](../../../../../openjiuwen/agent_teams/workflow/runner.py) · [路径函数](../../../../../openjiuwen/agent_teams/paths.py)

#### 重放顺序与快照收尾

带 `run_id` 时，`Journal.load()` 依次读旧共享 journal、旧共享 WAL、当前 run 的 journal、当前 run 的 WAL。文件缺失时跳过，解析时略过损坏的 JSONL 行，同一键由后读记录覆盖。缓存按调用键命中后校验签名，查询带 `run_id` 时还要求记录的 run ID 一致。缺少 run ID 的旧记录不会命中带 ID 的查询。省略 `run_id` 的兼容调用保持调用键与签名校验。重放命中的调用结果仍计入本轮快照使用的记录，只有新算出的调用结果才追加到 WAL。

带 `run_id` 的执行显式传入 `args` 时，使用并追加该 run 的 `args` 记录。冷启动续跑省略 `args` 时，引擎在重放后的记录中按同一个 `run_id` 查找 `args`，因此可从当前 run 或旧共享种子恢复原始输入。找不到记录时，`args` 保持为 `None`。省略 `run_id` 的兼容执行跳过这项参数持久化和恢复。

工作流正常返回且配置了快照路径时，`Journal.finalize()` 调用 `save()`，仅将本轮使用的记录按结构坐标排序，通过同目录临时文件和 `os.replace` 原子写入快照。引擎在持有 WAL 路径的正常完成分支先追加 `seal(completed)`，再走快照收尾。中断、取消或异常退出跳过正常快照收尾，已追加的调用结果和运行记录仍可供重放。各种入口的 `pause`、`seal` 与重拉判定见 [§4.6](#46-恢复入口与运行记录)。[重放和快照](../../../../../openjiuwen/agent_teams/workflow/engine/journal.py) · [引擎收尾](../../../../../openjiuwen/agent_teams/workflow/engine/runner.py)

#### WAL 保留与验证

WAL 在配置了路径时按需追加。加载时不压缩，写快照和正常收尾都保留 WAL，原 ID 能否重跑以启动守卫实际读到的 `seal` 为准，进度事件单独反映运行状态。按 run 隔离写路径，避免共享文件重写吞掉已追加记录。删除团队时整树清理（含 per-run 和旧共享文件），文件占用随 run 数增长，滚动老化仍待实施。

现行回归入口覆盖[重放顺序与 WAL 保留](../../../../../tests/unit_tests/agent_teams/workflow/test_journal.py)、[路径选择、共享读写与预演隔离](../../../../../tests/unit_tests/agent_teams/workflow/test_runner.py)、[冷启动参数恢复](../../../../../tests/unit_tests/agent_teams/workflow/test_engine.py)和[恢复与 seal 守卫](../../../../../tests/unit_tests/agent_teams/workflow/test_swarmflow_invoke_control.py)。[SDD-0027 §5 的设计取舍](../D_20260916_swarmflow-per-run-journal-wal/design.md#5-关键决策与权衡-adr)、[§7 的历史验证](../D_20260916_swarmflow-per-run-journal-wal/design.md#7-测试与验证)与 [F_40 的修订记录](../../../features/agent_teams/F_40_swarmflow-journal-wal-and-program-order.md#修订-2026-09-15撤销-compaction--waljournal-按-run_id-拆分--wal-永不主动删除)保留旧版行为的证据和迁移经过。

## 5. 关键决策与权衡 (ADR)

### 5.1 缓存接线在业务层，引擎签名零改动
- **选择：** `_resolve_journal_path` 在 `run_swarmflow` 算路径；`load_workflow_meta` 纯 AST 取名。
- **为什么：** 引擎不懂团队目录（业务无关铁律）；AST-only 避免为取个名字而把脚本顶层执行两遍。

### 5.2 program order 落盘（否决按完成顺序 append）
- **选择：** 按结构坐标排序写出。
- **为什么：** 并发完成时序随机 → 同脚本两次跑行序不同、无法 diff，违背"resume 确定、不读
  wall-clock"。时间序由带时间戳的 console 日志承担，journal 是内容缓存。

### 5.3 初版 WAL 写入与终态清理取舍
- **选择：** 新算出的记录即时 append WAL；`save` 纯写不删；`finalize` 校验后才删。
- **为什么：** 崩溃可能丢掉刚算出、还没落盘的记录——正是 WAL 要保护的，所以 append 必须 await 到
  落盘；拆出 `finalize` 防未来 mid-run checkpoint 复用 `save` 时误删 WAL。

### 5.4 暂停三步固定顺序 + `WorkflowAborted` 是 `BaseException`
- **选择：** `set abort_event → abort sessions → cancel task`；中止异常继承 `BaseException`。
- **为什么：** session supervisor 是独立 Task，顶层 cancel 够不到，必须先在控制器协程里完整中止
  否则泄漏；`BaseException` 才能穿透 parallel/pipeline 的 `except Exception`，否则在途 agent 被
  缓存成空结果、恢复时不重跑。

### 5.5 被否决的备选与取舍理由
- **在 Runner 上堆 `pause_swarmflow`/`resume_swarmflow`**：随控制操作增多接口爆炸；用户明确要一个
  统一控制器对象。
- **streaming 回调 / interact 控制消息**：改公共 API 风险大 / 把控制命令混进"给 LLM 的数据消息"
  通道，语义不纯。
- **纯 cancel 顶层 task（不加 abort_event）**：session turn 的 future 可能在 cancel 落地前被解析
  成空结果，引擎写空 turn（竞态）。pre-journal guard 消除竞态。
- **把 worker 改成 supervisor 让它可 abort**：改动大、违反"worker 单轮用完即弃"；run_once worker
  靠顶层 cancel 停止即可（finally 清理干净）。
- **WAL fire-and-forget（后台 flush）**：崩溃可能丢掉刚算出还没落盘的记录，自相矛盾。
- **`asyncio.to_thread` 做异步写 / 非原子 `write_text` + 删 WAL**：前者 owner 否决（aiofiles 更
  地道）；后者崩在写一半留半截 journal，解析半行会崩，反而更脆。

## 6. 影响面与兼容性

- **新增**：`runtime/background_task_controller.py`；`paths.py` 的 sessions/workflows 路径函数链 +
  `_safe_segment`；`engine/loader.py` 的 `load_workflow_meta`；`engine/errors.py` 的
  `WorkflowAborted`。
- **改动**：`engine/{journal,runner,primitives,runtime}.py`、`workflow/{runner,tool_swarmflow}.py`、
  `workflow/backends/*`、`harness/{native_harness,team_harness}.py`、`agent/*`、`core/runner/
  team_runner.py`。
- **兼容性**：引擎 `run_workflow` 签名零改动；`abort_event=None` / 不传控制器时行为与改动前一致。
- **文档修正**：`workflow/AGENTS.md` / `S_18` 旧表述"engine 仅依赖 stdlib"修正为"engine 不耦合
  agent_teams 业务模块，可用通用三方库（如 aiofiles）"——'仅 stdlib' 是对 swarmflow 脚本（用户
  代码）的约束，不是引擎的。

## 7. 测试与验证

以下保留初版执行记录，其中终态删除 WAL 的断言只适用于初版。现行正常收尾写入 journal 快照并保留追加式 WAL，加载也不会压缩 WAL。现行验证入口见[保留 WAL 的单测](../../../../../tests/unit_tests/agent_teams/workflow/test_journal.py)和 [§4.7](#47-journalwal-路径重放与保留)。

以下为初版验证记录，保留当时的 WAL 清理口径。

- `test_journal.py`（11 例）：program-order 序、字节稳定（乱序插入同样产物）、WAL 崩溃残留、仅靠
  WAL 恢复、WAL 覆盖 journal、命中不重写 WAL、`finalize` 删 WAL、`save` 保留 WAL、原子写无残留
  `.tmp`、半行容错、不一致保留 WAL。
- `test_pause_resume.py`（3 例，引擎级）：abort_event 预设挡所有 agent；A 完成后置位、B 在
  pre-journal guard raise、WAL 仅含 A；resume 命中前缀只重跑 B/C。
- `test_background_task_controller.py`：pause 三步顺序、resume relaunch、空集 no-op。
- `test_runner.py` / `test_paths.py`：`_resolve_journal_path` 三场景、`_safe_segment` 防穿越、
  `load_workflow_meta` 不留 `sys.modules` 条目。
- 真实 LLM e2e（手动）：party_planner 全原语，**每个 phase 边界都暂停+恢复一次**，结果
  `pauses=6 resumes=6 phases=6 human_replies=7 PASSED`——并抓出修复了 §4.4 的 session 上下文 bug。

## 8. 可观测性

- journal 文件逐行即执行顺序、字节稳定可 diff，便于人工排查与版本比对。
- **初版告警口径**：初版曾以 `finalize` 后 WAL 是否存在辅助判断完成。现行保留 WAL，运行终态应按持久化 `seal` 及进度事件各自判断。
- 暂停/恢复经进度事件可观测（`pauses`/`resumes` 计数）；恢复后会话上下文必须正确，否则进度发到
  错主题（外部 drain 卡死即症状）。

## 9. 风险与回滚

初版风险记录提到的 `unlink` 属于旧终态清理路径。现行快照仍使用同步的 `os.replace` 原子替换，WAL 不随每个 run 收尾删除。

- **`os.replace`/`unlink` 仍同步**：极端慢 FS 上微阻塞——元数据 syscall 通常 µs 级，可接受。
- **WAL 增长**：现行按运行追加并保留 WAL，删除团队时整树清理。保留策略与滚动老化的实施状态见 [§4.7](#47-journalwal-路径重放与保留)。
- **回滚**：不传控制器即退回"不可中断"；不传 journal_path 即退回"每次冷启动"。两者均向后兼容。

## 10. 开放问题 (Open Questions)

- [x] journal 行序按字典序还是执行序？→ 执行序（program order）。
- [x] 崩溃 durability 用 WAL 还是每步 save？→ WAL（增量 append，命中不重写）。
- [x] 暂停三步顺序？→ set event → abort sessions → cancel task。
- [ ] 是否需要 `fsync` 防断电 / OS 崩溃？（本期不做）
- [ ] `WorkflowAborted`（pre-journal guard）与 `CancelledError`（顶层 cancel）两条路是否合并为一？

## 11. 评审记录 (Iteration Log)

| 轮次 | 日期 | 版本 | 评审人 | 结论 | 主要修改/讨论 |
|---|---|---|---|---|---|
| 1 | 2026-06-24 | 1 | @arch-team | approved | 回溯归档；合并 F_38/F_40/F_43 为一份完整的中断恢复设计，内容以当前 HEAD 代码为准 |

2026-11-16，按本会话确认在 §4.6 集中记录运行控制、恢复宿主选择、返回状态和停止边界。原评审及验证记录沿用。

## 12. 实现记录与偏差

### 实际实现

以下记录初版落盘、暂停和恢复实现。初版 `finalize` 持久化后删除 WAL 的策略已被后续修订替代，当前 `Journal.finalize()` 调用 `save()` 写快照并保留 WAL。按 run 布局和旧共享文件的兼容规则见 [§4.7](#47-journalwal-路径重放与保留)。

- **落盘接线（F_38）**：`run_swarmflow` 经 `_resolve_journal_path` 把 resume / journal_path 指向同一
  文件；`load_workflow_meta` 纯 AST 取名；路径段 `_safe_segment` 防穿越。
- **初版 WAL + program order + 原子/异步 I/O（F_40）**：`journal.py` 按结构坐标排序落盘，sidecar WAL
  即时 append（对象身份判定），临时文件 + `os.replace` 原子写，`aiofiles` 异步、`asyncio.Lock`
  串行化 WAL append；`finalize` 校验 `used ⊆ saved` 后删 WAL。
- **暂停/恢复（F_43）**：`BackgroundTaskController` 三步 pause + relaunch resume，引擎 `abort_event`
  两 checkpoint，`WorkflowAborted(BaseException)` 穿透分支异常吞噬，恢复重置 session_id 上下文。

- **恢复信号与持久化中断记录**：[F_88](../../../features/agent_teams/F_88_swarmflow-relaunch-kind-and-seal-pause-semantics.md#数据结构--状态机) 对应 [§4.6](#46-恢复入口与运行记录) 的 `resume`、`relaunch` 与 `pause`、`seal` 语义。

### 与设计的偏差
- F_38 接线时发现有状态会话路径仍消费重构前的旧返回结构（F_37 重构遗漏），补独立 fix
  （`98933714`）对齐。
- F_43 真实 e2e 抓出恢复未重置 `session_id` 上下文的 bug，补 `89255dc3` 修复。
- 文档未提的代码细节：WAL append 用对象身份（`is`）而非值相等判定是否新鲜；`abort_event=None`
  时两 checkpoint 完全 no-op；解耦点是 `on_backend_ready` 回调；预演不传 abort_event。

### 链接

- [F_38 Swarmflow Resume Journal 落盘接线与 sessions/workflows 目录布局](../../../features/agent_teams/F_38_swarmflow-journal-persistence.md)
- [F_40 Swarmflow Journal:program-order 落盘 + 崩溃durable WAL + 原子/异步 I/O](../../../features/agent_teams/F_40_swarmflow-journal-wal-and-program-order.md)
- [F_43 Swarmflow 真实 pause/resume 中断恢复](../../../features/agent_teams/F_43_swarmflow-pause-resume.md)
- 原始特性记录：`agent-core` 仓 `F_38` / `F_40` / `F_43`，规约 `S_18`「Resume Journal 持久化」与
  「pause/resume 中断恢复」段。
- 关键代码：`workflow/engine/journal.py`、`workflow/engine/primitives.py`（两 checkpoint）、
  `runtime/background_task_controller.py`、`workflow/tool_swarmflow.py`（`relaunch`）、`paths.py`。
- commits 见 frontmatter `implementation.commits`。

### 遗留与后续
- `fsync` 未做（防进程崩溃够用，防断电 / OS 崩溃待评估）。
- WAL / journal 跨 run GC 与保留策略未做（随删除团队清理）。
- 多并发 swarmflow run 的暂停（控制器已遍历所有句柄支持）只覆盖单 run e2e。
- 暂停窗口内真人用同关联号提交的回复在恢复后的稳定匹配，逻辑已设计、未做专门 e2e。

## 13. 参考与关联设计

- SDD-0002（有状态会话与人机交互）：会话的"全命中重放"建立在本设计的 journal 之上；暂停时会话
  harness 的中止与本设计的三步衔接。
- SDD-0004（嵌套工作流与执行加固）：`WorkflowAborted` 穿透 parallel/pipeline 分支异常，与并发健壮
  性同源。
- SDD-0005（脚本定义增强）：`META["name"]` 必填、`resume_id` 续跑入口的执行层落点。
- 原始特性记录：`agent-core` 仓 `F_38` / `F_40` / `F_43` / `S_18`。

### 实施归属补充

- [Swarmflow worker 成员名稳定化与 isolation 入签名](../../../features/agent_teams/F_96_swarmflow-worker-name-stability-and-isolation-sig.md)。调用键派生 Worker 身份、同一 run 的 worktree 复用与缓存命中语义。隔离参数进入签名的细节继续由脚本 D 引用第 3 项。

当前实现入口 [team_worker_backend.py](../../../../../openjiuwen/agent_teams/workflow/backends/team_worker_backend.py) · [journal.py](../../../../../openjiuwen/agent_teams/workflow/engine/journal.py)。
