---
id: D-20261107-1635-agent-team-scheduled-dispatch
title: Team 任务图调度与验证闭环
legacy_title: AgentTeam 调度模式：任务图驱动的低通信协同与验证闭环
slug: agent-team-scheduled-dispatch
status: shipped
stage: archive
reviewers: []
created: 2026-08-20
updated: 2026-11-09
archived-date: 2026-11-09
version: 1
domain: scheduler
modules:
- agent-teams
legacy_module_refs:
- agent_teams
tags: [agent-team, scheduled-dispatch, task-graph, verification]
related:
- D-20261107-1635-swarmflow-script-enhancement-and-cc-alignment
- D-20261109-1544-subtask-resume
- D-20261109-1717-autonomous-task-board
author: '@alan_cheng'
author_note: 由历史 owner 字段原值迁移
type: D
files: []
legacy_related:
- SDD-0005
legacy_id: SDD-0015
legacy_path: .agents/agent-docs/feature-designs/proposals/SDD-0015-agent-team-scheduled-dispatch/design.md
renamed_at: '2026-11-07T16:35:37+08:00'
id_time_basis: normalization
path_topic: team-task-graph-scheduling
path_date: "2026-08-20"
path_date_note: "原稿 .agents/agent-docs/designs/proposals/SDD-0015-agent-team-scheduled-dispatch/design.md（Git blob fc2a843fca50f5dfca91b3a7b60c126e0dc33203）的 created。"
---

<a id="agentteam-调度模式任务图驱动的低通信协同与验证闭环"></a>

# Team 任务图调度与验证闭环

## 1. 背景与问题 (Why)

AgentTeam 既要支持开放问题中的自组织协作，也要高效执行责任人和步骤大体已知的标准流程。后者的典型场景是：
Leader 已经能把工作拆成“检索 → 实现 → 验证 → 汇总”的依赖链，成员职责也明确；只要前置任务正常完成，后续任务就应直接交给指定成员。此时继续让每个 Teammate 观察公共看板、自主认领，让 Leader 跟踪每个状态变化并发送协调消息，增加的是协议成本，而不是任务质量。

当前 AgentTeam 的自主模式在这类场景中有三类调度冗余：

1. **承接任务有额外模型循环。** 公共任务通常先进入可认领池，成员需先 `view_task` 再 `claim_task`，协议上至少多出两个工具循环步骤，之后才进入实际工作。
2. **新任务按“全员机会”传播。** `TASK_CREATED` 会唤醒可见该认领池的在线成员；Leader 的自主模式策略还要求在发布一批任务后向 `"*"` 广播，而广播会启动尚未运行的全体成员。对已知责任人的任务，这些唤醒多数不会转化为有效工作。
3. **Leader 位于稳定流程的热路径。** 自主模式的 TaskBoard handler 会把任务变化和看板概览交给 Leader，Leader 再做进展判断、协调和催办。规划稳定时，这部分模型唤醒和通信并非必要。

Swarmflow 已采用“规划前置、代码执行”的近似思路，但处在约束的另一端：规划由普通 Python 脚本承载，Worker 是一次性调用，没有 AgentTeam 的任务看板、成员通信和持续执行上下文。运行恢复依赖 journal 的内容寻址缓存；一次调用只有在结构调用路径与调用签名同时匹配时才命中。脚本中插入、删除或移动调用会改变结构路径，修改 prompt、label、phase、model 或 schema 会改变签名，并可能通过上游输出变化让下游级联失配。因此，运行中修改规划不仅要求模型写对新脚本，还要保护已完成部分的结构和内容身份，否则会产生冗余执行。这个约束仍在持续优化。

调度模式选择两者之间的中间点：

- 保留长期存活的 AgentTeam、任务数据库和 Teammate 在单个任务内的自主能力；
- 把 Leader 的分工与依赖规划前置为持久化任务图；
- 由确定性调度代码完成任务启动、依赖解锁、定向唤醒和验证门禁；
- 乐观假设规划在大多数时间稳定，Leader 退出稳态调度热路径；
- 仅在成员报告冲突、计划审批、验证停滞/超轮或需要改变任务图时重新介入。

所以，“调度模式”不是让 Leader 更频繁地派活，而是把 Leader 的稳定规划能力从每轮协调中抽取出来，变成一次前置规划加少量异常调整。

调度模式的另一个核心价值是**验证可编排性**。验证者集合、返工轮次和通过门槛由代码控制，可以稳定收集多验证者反馈、执行多轮返工并计算门禁。自主模式没有原生 reviewer 调度运行时，通常需要显式创建验证成员和验证任务；Swarmflow 则要在脚本中手写验证调用、聚合和分支控制。

本设计基于 `openjiuwen/agent_teams` 在提交 `5055ed2ac3f7a7ed7b1b020a823814bd14ba5e05` 的实现逆向整理。它记录“当前代码实际做了什么”，并明确标出提示词、旧规格和实现之间的偏差；不是把已有 feature/spec 文档重新转述一遍。

## 2. 目标与非目标

**目标**

- 给出调度模式的可独立评审定义，并明确它与自主模式、Swarmflow 的能力边界和适用条件。
- 记录 Leader 前置生成任务图、调度器接管稳态执行、Leader 异常介入的完整控制流。
- 以代码事实描述任务状态机、依赖图、单成员串行约束、定向投递、恢复扫描和验证门禁。
- 把“减少非必要模型循环、全员唤醒和 Leader 进展通信”转化为可验证的验收指标。
- 诚实记录已实现能力、接口占位/提示词漂移和已知正确性风险，为后续修正提供基线。

**非目标**

- 不在本设计中修改 `openjiuwen` 源码；本文是当前实现的追溯设计和后续收敛依据。
- 不用调度模式替代自主模式。开放探索、动态分工和需要成员横向协商的任务仍适合自主模式。
- 不用调度模式替代 Swarmflow。条件分支、循环、流式 pipeline 和高度确定的程序化控制流仍适合脚本。
- 不提供运行中的 `autonomous ↔ scheduled` 热切换；`dispatch_mode` 是构建期静态选择。
- 不承诺调度器理解任务语义或自动重规划。它只对持久化任务状态和依赖关系做机械协调。
- 不提供任意任务图重写。目前工具可新建子图、改内容、改责任人、取消任务和增加依赖，但不能删除依赖边、重开终态任务或直接把任务写回 `pending`。
- 不把验证者写成常驻 TeamAgent。当前 scheduled reviewer 是临时 `TeamHarness`。

## 3. 术语与上下文

| 术语 | 本文含义 |
|---|---|
| Leader | AgentTeam 的控制面 Agent；负责建队、前置拆解、异常决策和任务图调整 |
| Teammate | 默认常驻的执行成员，在调度模式下按分配执行任务；条件启用的内联成员可在任务结束后退场 |
| 调度模式 | `dispatch_mode="scheduled"`；任务创建时必须指定 assignee，由 `TeamScheduler` 按任务图定向启动 |
| 自主模式 | `dispatch_mode="autonomous"`；任务可无 assignee，成员从公共看板观察并认领 |
| 任务图 | 持久化任务节点与依赖边组成的 DAG，是调度模式的规划载体 |
| 稳态路径 | 规划未变化、依赖正常推进、验证未异常时，由代码完成的派发与流转路径 |
| 异常路径 | 冲突、计划审批、验证停滞/超轮、责任人变化或新增依赖等需要 Leader 判断的路径 |
| 验证门禁 | 任务完成后进入 `IN_REVIEW`，由多个临时 reviewer 投票并由代码计算 pass/fail 的流程 |
| Swarmflow | 以 Python `META + async def run(args)` 脚本承载控制流、以一次性 Worker 执行节点的编排模式 |

三个容易混淆的配置轴彼此正交：

- `dispatch_mode` 决定任务如何到达成员：自主认领或代码调度。
- `team_mode` 决定协作/思辨等团队形态，不等同于 dispatch mode。
- 成员的 `plan_mode` 决定任务启动后是否先进入 `PLANNING` 等待 Leader 审批，不改变任务由谁分配。

只有 scheduled Leader 会构造 reviewer 调度运行时，验证仍需由 `enable_task_verification` 启用。Leader 工具建队时可用本次 `build_team` 的运行参数关闭，框架建队沿用蓝图值。

## 4. 方案设计 (What / How)

### 4.1 总体架构

调度模式把协作拆为“模型规划面”和“确定性执行面”：

```text
                         模型规划面（低频）
  用户 ───────────────> Leader
                          │ 1. build/spawn
                          │ 2. create_task(整批 DAG，逐项 assignee)
                          │ 3. 异常时 update/create/cancel/reassign
                          v
  ┌──────────────────────────────────────────────────────────────────┐
  │                       持久化 Team 数据层                         │
  │ Task / Dependency DAG / Review Round / Review Vote / Mailbox     │
  └───────────────────────┬──────────────────────────────────────────┘
                          │ board event + 周期扫描 + self scan
                          v
  ┌──────────────────────────────────────────────────────────────────┐
  │                  TeamScheduler（Leader 内核）                    │
  │ 依赖就绪与单成员串行 │ CAS 启动 │ 定向投递/按需启动 │ 验证门禁    │
  └───────────────┬───────────────────────────────┬──────────────────┘
                  │                               │
          定向 mailbox + lazy start              │ 临时 reviewer harness
                  v                               v
       ┌──────────────────────┐        ┌────────────────────────────┐
       │ 长期存活 Teammate     │        │ verifier / inspector /     │
       │ 任务内自主执行        │        │ challenger，一次性验证      │
       │ 只完成自己的任务      │        │ 写入本轮 vote               │
       └──────────┬───────────┘        └─────────────┬──────────────┘
                  │ summary / note                  │ vote
                  └──────────────────┬────────────────┘
                                     v
                          通过 / 返工 / Leader 升级
```

实现边界如下：

- `CoordinationKernel` 为所有角色建立事件分发和协调处理器，但只为 `scheduled` Leader 构造休眠的 `TeamScheduler`。
- 新团队通过 Leader 工具或 `CoordinationKernel.start()` 建队，成功回调激活 scheduler。已有团队恢复后激活。暂停或停止会停用扫描。
- scheduler 与 coordination 并列消费内核事件：coordination 负责把需要模型知道的输入交给 Agent，scheduler 负责根据任务板决定“下一步应启动谁”。
- Leader 自己通过工具改动任务板时，内核把 self event 转为 `SCHEDULER_SCAN`，避免把同一条任务事件再次送回 Leader 模型，但仍能推动调度。
- scheduler 不按事件类型维护一套脆弱的流程状态机。事件只是“板可能变了”的提示，真正决策来自数据库全量重对账。

三种协作方式不是强弱排序，而是三个不同控制点：

| 维度 | 自主模式 | 调度模式 | Swarmflow |
|---|---|---|---|
| 规划载体 | 公共任务板上的可认领任务 | 带 assignee/reviewer 的持久化任务 DAG | Python 脚本控制流 |
| 谁决定责任人 | Teammate 观察后 `claim_task`；Leader 也可预分配 | Leader 前置指定，scheduler 机械执行 | 脚本在每个 `agent()` 调用处指定 |
| Worker 生命周期 | 长期 TeamAgent | 长期 TeamAgent | 一次性 TeamHarness Worker |
| 成员横向通信 | 支持 peer/broadcast | 普通 Teammate 只能报告 `leader` 或 `user` | Worker 无 TeamAgent 通信和 team tools |
| Leader 是否在稳态热路径 | 是；接收看板进展并协调 | 否；只接收终态摘要、升级及成员主动报告 | 否；通常是脚本运行的旁观者 |
| 规划变更 | 发布/更新任务，让成员重新观察和协商 | 修改持久化任务图，后续扫描重对账 | 修改脚本并重跑，依赖 journal 保住未变节点 |
| 恢复依据 | 数据库任务/消息状态 | 数据库任务/消息状态 + 重扫描 | journal 的结构路径和调用签名 |
| 自由度 | 最高，分工可涌现 | 中等，分工固定但任务内仍自主 | 最低，执行结构由脚本约束 |
| 适用任务 | 需求不确定、探索、成员需协商 | 步骤和责任人基本稳定、可能局部调整 | 控制流确定、需循环/条件/pipeline 的流程 |

调度模式的“中间态”体现在：它比自主模式少了分工自由和 peer 通信，但没有把 Teammate 降为一次性函数调用；它比 Swarmflow 更容易局部修改任务、保留成员上下文和处理开放式执行，但不能表达任意 Python 控制流。

### 4.2 数据流与时序

#### 4.2.1 正常任务链：Leader 只做一次前置规划

```mermaid
sequenceDiagram
    actor U as User
    participant L as Leader
    participant DB as Task DB / DAG
    participant S as TeamScheduler
    participant A as Teammate A
    participant B as Teammate B

    U->>L: 提交目标
    Note over L,DB: 团队入口按 bootstrap_mode 选择，已有团队走恢复
    L->>DB: 登记任务所需成员
    L->>DB: create_task([A任务, B任务 depends_on A])
    DB-->>S: SCHEDULER_SCAN / task event
    S->>DB: CAS A任务 PENDING -> IN_PROGRESS
    S->>DB: 写入 A 的 Leader mailbox 消息
    S->>A: 仅启动/唤醒 A
    A->>DB: member_complete_task(A任务, summary, note)
    DB->>DB: A COMPLETED，解除 B 的依赖
    DB-->>S: task completed/unblocked event
    S->>DB: CAS B任务 PENDING -> IN_PROGRESS
    S->>DB: 写入 B 的 Leader mailbox 消息
    S->>B: 仅启动/唤醒 B
    B->>DB: member_complete_task(B任务, summary, note)
    DB-->>S: task completed event
    S-->>L: 终态摘要；全部完成时发送 drained 摘要
```

关键性质：

- `create_task` 在同一个数据库事务写入任务节点、依赖边和受影响的任务状态。批内 `depends_on` 可前向引用。缺失端点、冲突任务 ID 或成环会拒绝整批变更，重复依赖边去重。任务正文预先溢写和提交后的事件发布分别在事务外执行。
- 无依赖且已指定 assignee 的任务先落为 `PENDING`；有未满足依赖的任务落为 `BLOCKED`，但仍保留 assignee。
- 开工扫描按成员分组。每个成员优先选 `resume_pending=True` 的待恢复父任务，再在候选中按 `updated_at`、`task_id` 选一个 `PENDING` 任务。
- 若该成员已有 `PLANNING`、`IN_PROGRESS` 或 `IN_REVIEW` 任务，新的任务继续排队。
- `start_task` 使用数据库 CAS 开工。普通任务按计划模式进入 `PLANNING` 或 `IN_PROGRESS`，待恢复父任务沿用原审批进入 `IN_PROGRESS`。开工时消费恢复标记，取得状态所有权后再投递。
- 投递顺序是“先写持久 mailbox，再尝试启动目标成员”。即使目标离线，任务指令仍可在恢复后读取；启动失败不会丢消息。
- 调度器按开工、交接补发、验票、退场、版本推送的顺序扫描，每次最多 4 轮。内联成员开关关闭时退场扫描跳过；挂起父任务的版本复核见子任务恢复设计。

#### 4.2.2 验证与返工：代码收集反馈并计算门禁

```mermaid
sequenceDiagram
    participant A as Author Teammate
    participant DB as Task / Vote DB
    participant S as TeamScheduler
    participant V as Temp Reviewer Harnesses
    participant L as Leader

    A->>DB: member_complete_task(task, summary, note)
    DB->>DB: IN_PROGRESS -> IN_REVIEW，review_round + 1
    DB-->>S: review scan
    par 每个 reviewer
        S->>V: 新建一次性 harness + reviewer prompt
        V->>DB: verify_task(task_id, decision, feedback)
    end
    S->>DB: 读取本轮所有 reviewer 的最新 vote
    alt 二元池收齐且有 fail，或二元池通过且评分池收齐未过线
        alt 未达到 max_review_rounds
            S->>DB: IN_REVIEW -> IN_PROGRESS
            S->>A: 聚合反馈，要求返工后再次完成
        else 达到轮次上限
            S-->>L: 升级失败摘要，请求人工改图/改任务/改验证
            S->>A: 发送一次返工摘要请求，任务保持 IN_REVIEW
        end
    else 所有门禁通过
        S->>DB: IN_REVIEW -> COMPLETED，解除下游依赖
        S-->>L: 任务终态摘要
        Note over A: 下次收到输入时获知验证通过
    else 仍有 reviewer 未投票
        S->>S: 等待所需票；运行中无票可 steer，结束无票可重跑
    end
```

当前结算按 reviewer 类型分池：

- `verifier` 与 `challenger` 组成二元池。代码等待池内全部投票后判定；任意一票 `fail` 都使本池失败。
- `inspector` 池收齐后按平均分判定，阈值为 `>= 0.85`，收齐但没有有效平均值也判失败。
- 混合模式先判二元池。二元池未收齐则等待，收齐且出现 `fail` 就可判失败，即使评分池仍缺票。二元池通过后再判评分池。整体通过要求所有配置的池都通过。
- 同一 reviewer 在同一轮可重复投票，tally 取当前轮中该 reviewer 的最新一票。

#### 4.2.3 冲突与规划变更：Leader 回到控制面

```mermaid
sequenceDiagram
    participant T as Teammate
    participant L as Leader
    participant DB as Task DAG
    participant S as TeamScheduler

    T->>L: send_message(to=leader) 报告冲突、阻塞或范围变化
    L->>DB: view_task / view_team
    alt 调整责任人
        L->>DB: update_task(assignee=新成员)
        DB->>DB: 对允许改派的 PENDING、BLOCKED、IN_PROGRESS 原地换 owner
        DB-->>T: 提交后向旧 owner 发布 TASK_REVOKED
    else 插入新前置任务
        L->>DB: create_task(depended_by=[已有下游])
        DB->>DB: 原子加入节点与依赖；受阻的已有下游转 BLOCKED
    else 改任务或取消
        L->>DB: update_task(title/content 或 status=cancelled)
    end
    DB-->>S: SCHEDULER_SCAN
    S->>DB: 重新读取事实并继续可执行节点
```

Leader 的介入触发不是一个完整的自动语义检测系统。当前明确存在的入口包括：Teammate 主动向 Leader 报告、plan-mode 提交计划等待审批、review stall/超轮升级、用户输入，以及 Leader 自己查看后修改任务图。scheduler 不会理解“两份结果语义冲突”，也不会自动生成替代计划。

### 4.3 接口与数据模型

#### 4.3.1 模式选择与工具面

蓝图静态字段：

```python
dispatch_mode: Literal["autonomous", "scheduled"] = "autonomous"
```

该值在 Agent 构建时写入 `TeamSpec`，随后决定 prompt policy、coordination handler 和工具变体。`build_team` 的 capability override 不包含 dispatch mode，不能在一次运行中临时改模式。

调度模式工具差异：

| 角色 | 自主模式 | 调度模式 |
|---|---|---|
| Leader `create_task` | `assignee` 可选，不暴露 reviewer | 默认须指派已有成员，可配置结构化 reviewer 与轮次上限。条件开启时支持内联 `member` |
| Teammate 接活 | `view_task` + `claim_task` | 无 `claim_task`；只接收 scheduler 指令 |
| Teammate 完成 | 通用完成/验证路径 | `member_complete_task`，只能完成自己名下任务 |
| Teammate 消息 | 可发 peer、Leader、user | 默认 `ReportToLeaderTool`，仅 `leader` 或 `user`。启用 `enable_member_messaging` 后使用 `ScheduledPeerMessageTool` |
| Leader 更新 | reviewer 字段被隐藏并在 invoke 层拒绝 | 可改 reviewer、轮次上限、assignee、内容、依赖或取消 |

未知 `dispatch_mode` 不会静默回退，而是在工具工厂按变体取值时失败。

#### 4.3.2 任务图输入

默认关闭内联成员时，`ScheduledTaskCreateTool` 的 `tasks` 数组每项采用以下结构：

```text
TaskGraphSpec
├── task_id?: string                 # 可显式给定，批内引用使用
├── title: string
├── content: string
├── assignee: string                 # scheduled 必填；必须是已存在且非 Leader 的成员
├── depends_on?: [task_id]           # 依赖已有或同批任务，允许前向引用
├── depended_by?: [existing_task_id] # 只用于把新任务插入已有依赖链
├── reviewer?: [
│     { type: verifier|inspector|challenger,
│       reviewer_id?: string,
│       instruction?: string }
│   ]
└── max_review_rounds?: int >= 1     # 只有配置 reviewer 时有意义
```

reviewer 的代码事实需要特别说明：

- 新格式输入通常只给 `type + instruction`；代码按类型在每个任务内生成 `verifier_1`、`inspector_1`、`challenger_1` 等 ID。
- 兼容旧字符串格式，旧值按 verifier ID 读入。
- reviewer **不再要求是团队 roster 中的真实成员**；唯一硬约束是 reviewer ID 不能等于 assignee。
- 旧注释/旧 specs 中“reviewer 必须是真实成员”的描述已经过期；运行时实际为临时 harness。

> **Requirement:** 默认关闭内联成员时，scheduled create_task SHALL 要求每个任务带一个已存在且非 Leader 的 assignee。
> **Scenario:** WHEN 内联成员关闭且 Leader 创建缺少 assignee、指向未知成员或指向自己的任务 THEN 整次调用失败，不产生悬空任务。

> **Requirement:** 批量建图 SHALL 是一次原子变更并拒绝有环图。
> **Scenario:** WHEN 同批某条边引用不存在的端点、重复 task ID 或形成环 THEN 全批不落库；WHEN 合法 THEN 节点、assignee 和边一起可见。

历史实施见 [F_55 补充实施](../../migration-references.md#ref-b3be83484df9afd1)，含 F_57 第 3 项原文及对应验证。

> **Requirement:** 同批依赖 SHALL 只用下游节点的 `depends_on` 表达。
> **Scenario:** WHEN `depended_by` 指向本批新节点 THEN 工具在图层之前拒绝；WHEN 指向允许增加依赖的已有节点 THEN 可把新任务楔入已有链路。计划中、执行中、验证中或终态的下游拒绝增加依赖，整批数据库变更回滚。

#### 4.3.3 任务状态机

```text
                           plan-mode
                 ┌────────────────────────┐
                 v                        │
PENDING ─────> PLANNING ─────> IN_PROGRESS ─────> COMPLETED
   │                │                │  │              ▲
   │                │                │  └──> IN_REVIEW ┘ pass
   │                │                │          │
   │                │                │          └── fail -> IN_PROGRESS
   │                │                │
   ├────> BLOCKED <─┴────────────────┘
   │          │
   │          └── dependencies resolved -> PENDING
   └────────────────────────────────────────────> CANCELLED

COMPLETED / CANCELLED 为终态，不可重开。
```

完整合法状态边以 `schema/status.py` 的 transition map 为准。与调度相关的核心不变量是：

- 单成员最多一个 active task；active 集合是 `PLANNING`、`IN_PROGRESS`、`IN_REVIEW`。
- blocked 任务保留 assignee；依赖解除后回到 `PENDING`，不需要 Leader 重新分配。
- 有 reviewer 的任务完成时进入 `IN_REVIEW` 并原子增加 `review_round`；无 reviewer 的任务直接完成。
- 任务处于 `IN_REVIEW` 时禁止修改 title/content，避免验证对象在投票中途变化。
- 改派可对已分配的 `PENDING`、`BLOCKED`、`IN_PROGRESS` 任务原地更换 assignee，并清除旧执行者的恢复标记。`PLANNING`、`IN_REVIEW` 和终态拒绝改派；有未终止子任务的 `BLOCKED` 父任务也拒绝。提交后尽力发布指向旧执行者的 `TASK_REVOKED` 和指向新执行者的 `TASK_CLAIMED`。调度模式由扫描根据数据库的当前承担者补发开工或接手指令。

#### 4.3.4 Review vote

review vote 按 team session 持久化并包含：

```text
(id, team_name, task_id, review_round, reviewer, decision, feedback, created_at)
```

票据追加写入。`decision` 保存二元票或格式化为两位小数的 inspector 分数。tally 读取当前 `review_round`，按 reviewer 取最大票据 ID。结算由 task manager/DAO 按任务状态条件更新，完成时解锁依赖。

> **Requirement:** scheduled reviewer SHALL 只为自己被配置为 reviewer、且当前处于 `IN_REVIEW` 的非本人任务投票。
> **Scenario:** WHEN reviewer 身份或任务状态不符 THEN `verify_task` 拒绝写入。工具输入没有 `review_round`，写入使用当次读取的任务轮次，DAO 不再复验。较早的票据不会进入新轮 tally，但迟到的 harness 若调用时任务已经进入新一轮、身份仍有效，工具没有原轮次参数可用于拒绝。

> **Requirement:** 二元 reviewer 池 SHALL 实现全票收齐后的任一 fail 否决，inspector 池 SHALL 以平均分 `>= 0.85` 通过。
> **Scenario:** WHEN verifier/challenger 全部通过且 inspector 收齐后平均分为 0.85 THEN 任务通过；WHEN 二元池收齐且出现 fail THEN 可以直接进入返工或升级。只有在二元池通过后才等待并结算评分池。

#### 4.3.5 Scheduler host 契约

`TeamScheduler` 依赖 kernel 提供的 host 能力，而不直接控制 Agent 生命周期：

- 读取 task manager 与 team backend；
- `auto_start_member(name)` 只启动指定成员；
- `deliver_input(content, use_steer=False)` 仅在摘要/升级时注入 Leader；
- 读取 Leader/Teammate spec，为临时 reviewer 构建 harness；
- 通过消息 DAO 以 Leader 身份写入定向 mailbox。

投递消息正文在数据库中存为空字符串，真正可读内容位于 message meta，由模板在交付时结合任务的最新 title/content/round 渲染。这样，离线成员恢复时看到的是当前任务事实，而不是创建消息时冻结的旧副本。

### 4.4 关键流程

#### 4.4.1 构建、激活与恢复

1. 仅 scheduled Leader 的 kernel 构造尚未激活的 scheduler。`bootstrap_mode` 默认 `leader`，仅在 `dispatch_mode="scheduled"` 时允许配置 `framework`。
2. `CoordinationKernel.start()` 先查团队记录。已有记录时调用 `recover_team()`，沿用原团队，不因蓝图选择 `framework` 而重新建队。成员当前都已退场也不代表团队已解散。
3. 无团队记录且为 `framework` 时，kernel 在首条用户输入入队前按蓝图的团队及 Leader 信息建队，能力沿用蓝图值。Leader 工具集移除 `build_team`，首轮协同准则经 `<team-policy>` 投递。`leader` 模式继续由 Leader 调用 `build_team`。
4. 新团队的建队回调激活 scheduler，已有团队恢复并建立事件订阅后激活。激活时立即扫描，对账库中待开工和待验证任务。pause/stop 停用扫描，恢复后再次对账。

这种“恢复后重扫事实”的设计把数据库状态作为真相。内存去重集合只减少同进程重复消息，不能作为正确性来源。

#### 4.4.2 开工扫描与定向唤醒

`_reconcile_starts` 的顺序是：

1. 读取全部 `PENDING` 任务，跳过无承担者或承担者已进入 `SHUTDOWN` 的任务。
2. 每个成员先选待恢复父任务，同类候选再按 `updated_at`、`task_id` 取最早一个。
3. 检查成员是否已有其他 active task。
4. `start_task` 以状态 CAS 获取开工权。
5. 重新读取任务当前值。
6. 以 Leader 身份写定向 mailbox。
7. best-effort 启动目标成员；失败只记录日志，持久消息留待恢复。

这条路径与自主模式形成直接对照：

```text
自主：发布 -> 全员看到机会 -> view -> claim -> 开工
调度：发布(已含 owner) -> CAS -> 只唤醒 owner -> 开工
```

因此，代码能确定消除的是调度协议中的 `view_task + claim_task` 和非 owner 唤醒；实际 token/时延收益仍需基准测量，不能仅凭设计宣称固定百分比。

#### 4.4.3 Teammate 执行与通信边界

调度模式没有取消 Teammate 的任务内自主性。Teammate 仍可使用自己的工具、工作区和上下文解决任务；plan-mode Teammate 仍可先提交执行计划。但其团队协同能力被收窄：

- 不能 `claim_task`，也不应轮询公共任务池；
- 用 `member_complete_task` 提交自己名下任务的 `summary`（摘要）和 `note`（详情），随完成或送审写入任务行。未传的字段保留原值。下游开工交接只展示直接上游的摘要，缺摘要时可取 `note` 首个非空行，摘要在渲染时可截断。完整说明可用 `view_task(action="note", task_id=...)` 查询，验证请求可携带摘要及完整详情。
- 默认 `ReportToLeaderTool` 仅允许 `leader` 或 `user`。蓝图显式启用 `enable_member_messaging` 后，`ScheduledPeerMessageTool` 支持向成员单播、组播或广播，并保留 `leader` 角色词的解析。
- 成员消息先写入邮箱，再由 Leader 的消息处理器尽力拉起同伴。单播或组播按收件人启动 `UNSTARTED` 或恢复 `DORMANT` / `ERROR` 成员。广播只启动 `UNSTARTED`，不恢复休眠或异常成员。正常开工及下游交接仍由 scheduler 和任务行驱动，完成或送审无需另发汇报。

Leader 自己仍保留完整消息能力，但 scheduled policy 明确要求不要为正常 handoff 广播。scheduler 的 `_send_as_leader` 直接走定向 mailbox 和 `auto_start_member(target)`，不会调用会启动全体成员的 Leader `send_message` 工具。

#### 4.4.4 验证者生命周期与结算

当前 reviewer 执行不是“唤醒一名 TeamAgent”，而是：

1. 从 reviewer 配置读取 type、ID、instruction。
2. 使用 Teammate spec（缺失时回退 Leader spec）构造一个新的 `TeamHarness`。
3. 为该 harness 绑定 reviewer 身份的 `TeamTaskManager`，在团队 base agent spec 的原有工具上额外挂 `verify_task` 与 `view_task`。
4. 按 verifier/inspector/challenger 生成不同 system prompt，再渲染包含任务信息的验证 prompt。
5. 运行后释放 harness。返回文本含 `181001` 时更换 harness 重试，一次派发最多尝试 3 次，含首次。这个模型调用重试与无票后的重新派发分别计数。
6. reviewer 通过 `verify_task` 把票写入数据库，scheduler 在后续 scan 中统一 tally。

这样做的优点是 reviewer 不占 roster、不需要长期唤醒、不会参与普通协同；验证集合可以直接按任务声明。代价是它绕开了常驻成员的 mailbox 和生命周期管理，后台任务取消边界见 §9。

结算流程：

- **pass：** task 完成并解锁依赖。调度器向 Leader 投递含完成摘要的终态消息。通过验证本身不唤醒 author，author 下一次收到输入时由任务结果通道获知验证通过。
- **fail 且未到上限：** 聚合所有失败反馈和 inspector 平均分，task 回到 `IN_PROGRESS`；author 被定向唤醒返工。下一次完成会进入新 round。
- **fail 且达到上限：** task 保持 `IN_REVIEW`，Leader 收到升级；author 收到一次返工摘要请求，等待 Leader 修改任务、责任人、验证策略或取消。
- **票未齐：** 运行 600 秒后仍未投票时，向运行中的 reviewer harness steer 一次。运行结束仍无票且任务还在同一轮时，释放该 reviewer 的派发标记，活动调度器重新扫描。每轮每 reviewer 最多两次无票运行，耗尽后向 Leader 升级。任务超过 `review_stall_timeout` 也可独立升级，仍保持 `IN_REVIEW`。
- **无 reviewer 的 IN_REVIEW：** 仅记录 warning，没有自动恢复路径。

失败反馈还可异步送入 `TeamSkillEvolutionRail`，任务级 callback 不阻塞调度；全任务 drained 时才等待相关反馈任务结束并做 team 级 finalize。这是旁路能力，不参与 pass/fail 正确性。

#### 4.4.5 Leader 调整规划

当前“修改任务图”是几类受限操作的组合，而不是一次任意 DAG patch：

- 批量 `create_task` 新建子图；
- 用新任务的 `depended_by` 把它插到已有任务之前；
- `update_task(assignee=...)` 可为未分配的任务指定承担者，也可对符合条件的已分配任务原地改派。改派清除恢复标记及上一位承担者的 `summary` / `note`，任务状态保持原值。自主模式预指派任务复用同一改派逻辑； DAO 在同一条条件更新中核对原承担者及状态 `PENDING`、`BLOCKED` 或 `IN_PROGRESS`，条件不满足则不更新。
- `update_task(title/content=...)` 修改非 review 中的任务内容；
- `update_task(add_blocked_by=[...])` 增加前置依赖；
- `update_task(status="cancelled")` 取消单个或全部任务；
- 修改/清空 reviewer，或调整 `max_review_rounds`。

当前不支持删除依赖边、直接设置 `status="pending"`、用 `action="reassign"`、改派 `PLANNING` 或 `IN_REVIEW` 任务、标记完成或重开终态任务。Leader 若需要大幅改图，通常应取消旧节点并创建新节点。人类成员持有且仍在 team 中的 active task 对 Leader 是锁定的，不能编辑、取消或改派，只能联系该人完成/释放。

#### 4.4.6 与 Swarmflow 的规划调整差异

调度模式的任务节点具有稳定 task ID，已完成节点是数据库终态。给后续节点改 assignee、增加依赖或新建子图，不会让既有 completed task 因“代码位置变化”重新运行。

Swarmflow 的 `agent()` cache key 则由结构路径组成，例如 `("call", ordinal)`、`("par", block, branch)`、`("pipe", block, item, stage)`；signature 是 prompt 与身份选项、schema（有状态 session 还含 history）的 SHA-256。只有 key 和 signature 都相同才跳过 backend。由此得到：

- 在已完成调用之前插入同级结构节点，可能改变后续 ordinal，使其 miss；
- 改已完成调用的 prompt/model/schema 会直接 signature miss；
- 上游重新执行产生不同结果，若嵌入下游 prompt，会使下游级联 miss；
- 使用裸 `asyncio.gather/create_task` 绕开 DSL 会竞争结构计数器，代码只发 warning，可能破坏 resume key；
- 脚本必须保持纯确定性，loader 会对 time/random/datetime/uuid 等风险发 lint warning。

因此，Swarmflow 的计划调整是“修改可执行程序，同时维持 journal 身份”；调度模式的计划调整是“修改持久化业务图，由状态机保护已完成节点”。前者表达力更高，后者对局部动态调整更稳健。

#### 4.4.7 条件启用的任务内联成员与退场

`INLINE_TASK_MEMBER_ENABLED` 当前为 `False`。默认调度入口不暴露 `member`，直接调用工具传入非 `null` 的 `member` 也会被拒绝。相应提示词片段与退场扫描都由开关控制。Leader 的调度版 `create_task` 还要求团队名册非 `predefined` 才暴露内联字段。

启用后，内联 `member` 指定新成员和 `lifetime`，工具将该成员名绑定为任务承担者。同批其他任务也可引用该成员。成员行先登记，再提交任务图；建图失败时尝试删除本批尚未启动的成员，失败记录日志。成员登记与任务图事务是两个步骤。

内联原生成员可选 `isolation: "worktree"`，其他取值在写库前拒绝。原生路径将该值交给共用登记入口及宿主 worktree 校验；外部 CLI 成员和解析后确定为外部运行时的专家均在写库前拒绝该字段。任务退场只变更成员生命周期；worktree 仍由团队级收尾流程处理。

退场策略保存在成员行的 `options.lifetime`。扫描候选必须配置该策略且处于 `READY`。调度器还检查名下无未终态任务及无未读消息，再发出普通 `shutdown_member` 请求。`BLOCKED` 父任务和 `IN_REVIEW` 任务都算未终态。

成员收尾后按策略进入 `SHUTDOWN` 或 `DORMANT`。休眠请求后若在落入 `DORMANT` 前收到未读输入，邮箱处理先交付该输入，再由轮次收尾进入休眠。已休眠成员可随定向交接恢复，广播不触发唤醒。`SHUTDOWN` 成员的任务由开工与交接扫描跳过。临时 reviewer 的验证生命周期独立维护。

代码入口见 [任务内联成员开关](../../../../../openjiuwen/agent_teams/constants.py)、[Leader 建图工具](../../../../../openjiuwen/agent_teams/tools/tool_task.py) 和 [调度扫描](../../../../../openjiuwen/agent_teams/agent/scheduling/scheduler.py)。

### 4.5 配置与开关

| 配置 | 默认值 | 生效范围 | 当前语义 |
|---|---:|---|---|
| `dispatch_mode` | `autonomous` | Blueprint / build-time | `scheduled` 才构造 TeamScheduler 和 scheduled 工具/prompt；无运行时切换 |
| `bootstrap_mode` | `leader` | Blueprint / 启动 | `framework` 仅适用于 scheduled，无团队记录时由框架建队 |
| `enable_member_messaging` | `false` | Blueprint / 工具装配 | scheduled 成员默认仅发 `leader` 或 `user`，开启后允许成员互发 |
| `INLINE_TASK_MEMBER_ENABLED` | `False` | 代码常量 | 控制调度版 Leader 的内联成员入口及退场扫描，固定名册仍关闭内联创建 |
| `enable_task_verification` | `false` | Blueprint ceiling + build override | 蓝图允许且本次 build 未关闭时，scheduled create/update 才保留 reviewer |
| `default_max_review_rounds` | `3` | Team | 任务未配置专属上限时的 review fail 返工轮数上限；必须 `>= 1` |
| `review_stall_timeout` | `1800s` | Team | 本轮长期票不齐时升级 Leader；必须 `> 0` |
| `_REVIEW_NUDGE_SECONDS` | `600s` | 代码常量 | 仍在运行且未投票时向该 reviewer steer 一次 |
| `_MAX_REVIEW_RUNS_PER_ROUND` | `2` | 代码常量 | 每个任务、轮次和 reviewer 的无票运行上限 |
| `_MAX_SCAN_PASSES` | `4` | 代码常量 | 单次 scan 的有界不动点迭代次数 |
| `stale_claim_idle_timeout` | `600s` | 主要为 autonomous | 调度模式当前未使用 autonomous 的单调 idle-clock 实现，见 §9 |
| `stale_pending_idle_timeout` | `600s` | autonomous Leader | 调度模式不依赖 Leader 对公共 pending 池做 stale 扫描 |

验证开关以蓝图为上限。Leader 工具建队时可在蓝图允许的前提下关闭本次门禁。框架建队直接沿用蓝图值。即使 scheduled create schema展示 reviewer，invoke 时若 verification 实际关闭，create 会把 reviewer 清空；update 的当前实现也会把 reviewer 条目清空。后者是静默行为，与同文件“应明确拒绝而非静默”的注释目标不完全一致，列为实现偏差。

回退策略不是热切换现有团队，而是：新建/重新构建蓝图为 `dispatch_mode="autonomous"`；若只需停用门禁，则关闭 `enable_task_verification`。已有 scheduled 团队暂停后仍按其原 `TeamSpec` 恢复。

## 5. 关键决策与权衡 (ADR)

### 5.1 用持久化任务图承载前置规划

- **决策：** Leader 在执行前为任务声明依赖和 assignee，任务图成为调度真相。
- **背景：** 标准流程的责任人和主要依赖通常稳定，继续用模型发现“下一步谁做”会重复消耗 loop。
- **备选与理由：** 继续用公共任务池可保留最大自由度，但无法消除观察/认领和全员唤醒；改用 Swarmflow 脚本可表达更强控制流，但动态改写和 journal 身份保护更难。任务图在两者之间提供稳定 ID、局部变更和持久状态。
- **影响：** Leader 必须先建立成员再建图；粗拆分质量成为吞吐关键，漏配 owner 的任务不会运行。

### 5.2 Leader 退出稳态调度热路径

- **决策：** 依赖解锁、开工、定向唤醒和验证结算由代码完成；Leader 只处理异常和规划变化。
- **背景：** 每个正常状态变化都唤醒 Leader，会把规划能力退化成重复的状态搬运。
- **备选与理由：** 让 Leader 在每条边完成后发下一条指令，语义灵活但成本和延迟随任务数线性增加；scheduler 扫描无法理解语义，却能可靠处理机械状态转换。
- **影响：** scheduler 必须提供终态摘要和明确升级，否则 Leader 会在低通信设计下失去必要信息。

### 5.3 用“事件提示 + 全板重对账”而非事件状态机

- **决策：** 任意相关 task/member event 只触发 scan，scan 从数据库事实重建下一动作。
- **背景：** 事件可能重复、延迟或在暂停期间错过；恢复时也可能没有新事件。
- **备选与理由：** 为每种事件编码精确增量转移效率略高，但恢复和乱序处理复杂，容易让内存状态偏离任务板。数据库 CAS + 重扫更容易保证最终推进。
- **影响：** 每次 scan 有列表查询成本；通过最多 4 pass、按成员单任务和内存去重控制放大。

### 5.4 先持久消息，再按需启动单个成员

- **决策：** handoff 先写 mailbox，再调用 `auto_start_member(target)`。
- **背景：** 目标成员可能离线、正在启动或启动失败；消息不能依赖一次即时进程调用。
- **备选与理由：** 直接 steer 在线 Agent 延迟低，但离线时丢失；Leader 广播可靠覆盖所有人但造成全员成本。持久定向消息兼顾可靠性和最小唤醒。
- **影响：** 投递以至少一次为现实语义；恢复时可能重复提示，但 task CAS 防止重复取得执行权。

### 5.5 一个成员同一时间只持有一个 active task

- **决策：** `PLANNING`、`IN_PROGRESS`、`IN_REVIEW` 共用一个 active slot。
- **背景：** 长期 Agent 的上下文和工具循环需要清晰当前任务；同时推进多个任务会混合完成语义和 review 归属。
- **备选与理由：** 每成员多任务并行可提高资源利用率，但要求多上下文/多 harness 调度，不符合当前 TeamAgent 生命周期。需要并行时应多建成员或用 Swarmflow fan-out。
- **影响：** 一个长时间 review 会阻塞该 author 的后续任务，review stall 的处理直接影响吞吐。

### 5.6 验证者用临时 harness，门禁用确定性代码

- **决策：** reviewer 不占常驻 roster；每轮由 scheduler 创建临时 harness，票据持久化后由代码结算。
- **背景：** 验证是任务级弹性容量，常驻验证成员会增加空闲生命周期和自主协调任务。
- **备选与理由：** 常驻 TeamAgent 可复用上下文和 mailbox，但要占 team member、处理认领/唤醒；让 Leader 汇总自由文本则无法稳定实现多轮门禁。临时 harness + 结构化 vote 更易验证。
- **影响：** reviewer 生命周期与常驻成员不同，需要单独处理取消、重试和无票；当前实现尚未完全收敛这些边界。

### 5.7 dispatch mode 采用构建期静态选择

- **决策：** `dispatch_mode` 固化在 blueprint/TeamSpec，不作为 build capability 动态覆盖。
- **背景：** 两种模式暴露不同工具、提示词和事件语义；热切换会让已存在的无 assignee 任务、peer 消息和 reviewer 状态失去解释。
- **备选与理由：** 运行时切换更灵活，但需要任务迁移协议、tool card 重建和成员提示更新，当前没有安全实现。
- **影响：** 回退必须通过新 team/新蓝图完成，不能把正在运行的 scheduled team 原地改为 autonomous。

### 5.8 被否决的备选与取舍理由

- **所有任务都使用自主认领：** 保留最大自由度，但标准流程仍付出无效观察、认领和广播成本。
- **所有流程都生成 Swarmflow：** 控制最强，但把局部计划调整转化为脚本改写和 journal 身份维护，对模型与提示信息要求过高；还会失去长期成员协作语义。
- **Leader 逐步发送每一次 handoff：** 简单直观，却把 Leader 永久留在热路径，无法达到低通信目标。
- **任务事件直接携带并执行下一动作：** 减少查询，但对重复/乱序/恢复不稳，不如任务板重对账。
- **Reviewer 必须是常驻真实成员：** 生命周期统一，但浪费 roster 和唤醒；对每任务不同验证角色也不灵活。
- **用多数票统一所有 reviewer：** 简单但弱化了 verifier/challenger 的一票否决和 inspector 的连续评分含义。当前实现选择按角色分池；门槛仍应产品化而非永久硬编码。

## 6. 影响面与兼容性

### 6.1 代码影响面

| 模块 | 当前职责/变化 |
|---|---|
| `schema/blueprint.py` | 声明静态 dispatch、建队方式、成员互发及验证配置 |
| `agent/coordination/kernel.py` | 只为 scheduled Leader 构造/激活 scheduler，组合协调事件与调度 scan，提供定向启动和 Leader 注入 |
| `agent/scheduling/scheduler.py` | 开工重对账、定向 handoff、临时 reviewer、门禁结算、返工/升级、终态 digest |
| `agent/coordination/dispatcher.py`、`handlers/task_board.py`、`handlers/stale_task.py` | 选择模式 handler；autonomous 把公共任务变化交给成员/Leader，scheduled 抑制普通 board 唤醒并保留定向控制 |
| `tools/tool_factory.py` | 按 dispatch mode 选择 task/message/completion 工具变体 |
| `tools/tool_task.py` | scheduled create 必填 owner，reviewer 结构，图变更和 Leader update 契约 |
| `tools/task_manager.py` / `tools/database/*` | 原子 DAG、CAS 状态转换、依赖解锁、review round/vote 和最新票 tally |
| `prompts/*` / `tools/locales/*` | 向 Leader/Teammate 解释前置规划、无认领、完成交接和异常介入策略 |
| `workflow/*` | 不被 scheduled runtime 调用；只作为 Swarmflow 对比边界 |

### 6.2 兼容性

- 默认仍是 `autonomous` 且 verification 默认关闭，现有蓝图不会因新增 scheduled 语义自动改变。
- 数据层继续允许无 assignee 任务以服务 autonomous；scheduled 工具在边界层收紧为必填。
- 旧 reviewer 字符串可读并升级为 verifier，减少历史数据迁移需求。
- review 表按 team session 隔离，恢复时保留轮次和票；scheduler 内存去重不持久化，恢复可能重发但不应重复结算。
- autonomous update schema 隐藏 reviewer，并在直接 invoke 时明确拒绝该参数；正常 autonomous 路径没有 reviewer 调度器。

### 6.3 已确认的代码/文档偏差

| 偏差 | 当前代码事实 | 影响 |
|---|---|---|
| 旧规格称 reviewer 必须是真实 team member | `_validate_reviewers` 只做 self-review 检查，scheduler 创建临时 harness | 评审与测试应按临时 reviewer 模型，不应依赖 roster |
| 旧规格/文档描述 2/3 阈值 | 当前是 binary pool 任一 fail 否决，inspector 平均分 `>=0.85` | 产品语义与历史文档不一致，必须以代码为准 |
| prompt 示例使用 `update_task(action="reassign")` 或 `status="pending"` | schema 无 `action`，status enum 只有 `cancelled`；改派应传 `assignee` | Leader 可能按提示调用不存在的接口，导致规划恢复失败 |
| 旧说明将改派描述为 reset 到 pending，或限于 `IN_PROGRESS` | 当前允许 `PENDING`、符合条件的 `BLOCKED` 和 `IN_PROGRESS` 原地改派 | 改派清除恢复标记；新执行者按普通交接处理 |
| prompt 声称更新内容会撤销 claim 并回到 pending | 当前内容更新保留状态/assignee；`IN_REVIEW` 直接禁止内容修改 | Leader 对运行中变更的预期可能错误 |
| verification 关闭时 update 注释主张明确拒绝 | scheduled update 实际把 reviewer entries 静默清空 | Leader 可能误以为门禁已配置 |
| 调度模式旧 stale sweep 仍按 DB `updated_at` | autonomous 已改用恢复后重置的单调 idle clock，scheduled 未同步且把 `IN_REVIEW` 算 active | 长 pause/resume 后可能产生误判提醒；review 也可能被错误当作执行停滞 |

这些偏差不是文字润色问题，其中 prompt/tool schema 漂移会直接影响模型能否正确调整规划，应优先修复。

## 7. 测试与验证

### 7.1 当前代码验证结果

在代码基线 `5055ed2a`、Python 3.11.14 下执行：

```text
tests/unit_tests/agent_teams/agent/test_team_scheduler.py
tests/unit_tests/agent_teams/test_review_voting.py
tests/unit_tests/agent_teams/agent/test_review_feedback_evolution.py
结果：36 passed

tests/unit_tests/agent_teams/agent/test_mode_handlers.py
tests/unit_tests/agent_teams/test_dispatch_choice.py
tests/unit_tests/agent_teams/test_verify_gate.py
tests/unit_tests/agent_teams/tools/test_member_complete_task.py
tests/unit_tests/agent_teams/tools/test_tool_variants.py
tests/unit_tests/agent_teams/test_team_tools.py
tests/unit_tests/agent_teams/test_database.py
结果：349 passed, 14 skipped
```

合计 399 项：385 passed、14 skipped。调度器测试覆盖 assigned pending 开工、无正文 meta handoff、单成员串行、plan mode、依赖解锁、inactive 忽略、review pass/fail/超轮/stall/重提醒、终态 digest、门禁边界和反馈演进。

第一组测试另产生 14 条 `scheduler.py:231` 的 `AsyncMock` coroutine 未 await warning，原因是测试替身把同步 `task_verification_enabled()` 模拟成 async；不等同于生产逻辑失败，但应修正 fixture，避免 warning 淹没真实异步泄漏。

### 7.2 验收标准

1. **定向启动：** 创建 N 个分配给不同成员的就绪任务时，只启动有就绪任务的目标成员；不调用全员 startup/broadcast。
2. **无认领：** scheduled Teammate 工具集中不存在 `claim_task`；一次正常 handoff 不要求 `view_task` 后再认领。
3. **单成员串行：** 同一成员的第二个任务在第一个处于 planning/progress/review 时保持 pending。
4. **依赖正确：** 所有前置依赖进入终态后，阻塞节点转为 `PENDING`。`COMPLETED` 与 `CANCELLED` 都能解除依赖，仍处于返工或验证中的前置任务继续阻塞。
5. **恢复推进：** scheduler 重启后只依赖数据库即可继续 pending/review；重复 scan 不重复状态结算。
6. **验证收齐：** 每轮按 reviewer ID 收集最新票，旧轮票不参与；binary/inspector/mixed 的边界值与 §4.2 一致。
7. **返工与升级：** fail 未超轮回到 progress 并给 author 聚合反馈；超轮/stall 保持 review 并只向 Leader 升级一次（单进程内）。
8. **图调整：** `PENDING`、可改派的 `BLOCKED` 和 `IN_PROGRESS` 原地更换承担者，清除待恢复标记；挂起且仍有未终止子任务、计划审批中、验证中及终态的改派被拒绝。插入前置、取消和增加依赖后按新图推进，已完成节点不重跑。
9. **提示词契约：** 所有 Leader 示例参数均必须通过当前 ToolCard schema；不得再出现 `action=reassign`、`status=pending` 等幽灵接口。
10. **完成与通信：** 摘要、详情与完成或送审一起保存，下游按需读取，验证通过不唤醒提交者。成员互发开关只改变可达收件人，完成交接仍走任务行。
11. **建队与恢复：** 框架模式仅在无团队记录时建队，已有团队恢复后继续对账待开工和待验证任务。

### 7.3 效率验证方案

当前仓库没有证明调度模式节省固定 token 百分比的 benchmark。上线评估应对同一批稳定 DAG 做 A/B：

| 指标 | 预期方向 |
|---|---|
| 每个任务进入实际工作前的模型轮数 | scheduled 低于 autonomous，目标去掉 view/claim 两个工具步骤 |
| 每批新任务唤醒的非 owner 成员数 | scheduled 为 0 |
| Leader 因纯进展变化被唤醒次数 | scheduled 接近终态任务数 + 异常数，而非所有状态变化数 |
| 成员间消息数 | scheduled 无 peer/broadcast；只统计 author→Leader 报告和 scheduler 定向指令 |
| 从依赖解锁到下游开工的 p50/p95 | scheduled 应只含 DB/event/目标 startup 延迟 |
| 重复执行率 | task completed 不重跑；与修改 Swarmflow 脚本后的 cache miss 率对照 |
| review 收齐率/平均轮次/超时率 | 验证闭环的健康度和门禁成本 |

## 8. 可观测性

### 8.1 当前能力

当前 scheduler 主要依赖结构化/半结构化日志：激活、扫描失败、成员开工、临时 reviewer 创建、review pass/fail、重提醒、stall/超轮升级、feedback rail 异常和全部完成摘要。进展与任务状态还可从持久化 Task/Message/ReviewVote 表还原。临时 reviewer 的 spawn 日志当前还存在格式占位符缺失（传了参数但消息中没有 `%s`）的问题，可能产生 logging error，应修复后再依赖该日志做统计。

但当前没有一套完整的 scheduler 指标、scan trace 或“为什么跳过某任务”的可查询决策记录。派发、无票运行次数、升级与终态摘要的内存记账也没有持久观测面。

### 8.2 建议指标

- `agent_team_scheduler_scan_total{trigger,result}` 与 `scan_passes` histogram。
- `task_dispatch_latency_seconds`：pending/unblocked 到 CAS start。
- `member_target_start_total{result}` 与非目标成员 wake count。
- `task_dispatch_skip_total{reason=member_busy|no_assignee|cas_lost}`。
- `review_round_duration_seconds{result=pass|fail|stall}`。
- `review_vote_pending{type}`、`review_temp_harness_total{result,retry}`。
- `review_escalation_total{reason=stall|max_rounds|no_reviewer}`。
- `leader_scheduler_injection_total{kind=completion|drained|review_escalation}`。
- `scheduler_duplicate_delivery_total`，用于识别恢复后的至少一次重发。
- `task_graph_mutation_total{operation,result}` 与 cycle/missing endpoint 拒绝原因。

每个日志/trace 至少携带 `team_name`、`session_id`、`task_id`、`review_round`、`member/reviewer` 和 scan trigger；不得把完整任务 content 或 reviewer feedback 默认打到高基数指标标签。

## 9. 风险与回滚

| 风险 | 代码事实与后果 | 缓解/回滚 |
|---|---|---|
| 前置规划错误或过粗 | scheduler 不理解语义，只会忠实执行错误 assignee/依赖 | 由 Leader 查看并通过 create/update/cancel/reassign 局部改图；大改时取消旧图重建 |
| Leader 信息不足 | scheduled 抑制普通 board wake；若成员不报告语义冲突，Leader 不会自动发现 | 明确 Teammate report 契约；对 stall/超轮和终态保留 digest；增加异常指标 |
| 内存去重不持久 | scheduler 重启后可能重发 handoff、review dispatch、digest 或 escalation | task/review settle 用 DB CAS 保证状态正确；后续把必要 delivery ledger 持久化 |
| reviewer background task 未纳管 | `_dispatch_to_reviewer` 用裸 `asyncio.create_task`，scheduler 不保存/取消该 task；pause/stop 后 reviewer 仍可能写票 | 把 reviewer task 纳入 scheduler task registry，deactivate 时取消/等待；修复前可关闭 verification |
| reviewer 重派与轮次隔离 | 派发按 `(task_id, review_round, reviewer)` 去重，无票有界重派。旧 harness 若运行到下一轮才调用工具，投票仍按当次读取的轮次归属 | 持续核对重派与跨轮生命周期。旧版本留下的 synthetic reviewer 邮件属于存量兼容问题 |
| stale 误判 | scheduled stale handler 用 DB wall-clock `updated_at`，长 pause 后恢复可能立刻被判 stale，并包含 `IN_REVIEW` | 对齐 autonomous 的 monotonic idle baseline，并把 review stall 只交给 scheduler |
| prompt/tool 漂移 | Leader 被提示调用不存在的 action/status，异常时恰好无法修图 | 用 ToolCard schema 生成示例/契约测试；修复 §6.3 所列 prompt |
| 固定门禁不适合所有任务 | 0.85 和角色池规则硬编码，无法按任务定制阈值/策略 | 先保证当前规则可见；未来将 policy 版本化并写入任务，避免静默改语义 |
| active slot 被 review 阻塞 | author 的任务停在 IN_REVIEW 时不能接下一项 | 提高 reviewer 可靠性、缩短可配置 stall；必要时 Leader 清 reviewer/取消/改图 |
| scan pass 上限导致一轮未完全推进 | 超过 4 层即时动作时本轮停止 | 后续 task/event/poll 会再次触发；监控 pass=4 的频率 |

**降级顺序：**

1. 验证异常时关闭 `enable_task_verification`，保留 scheduled 定向分配。
2. scheduler 异常时暂停 team，人工检查任务板；修复后恢复会重扫。
3. 新建 autonomous 蓝图和团队迁移未完成工作。不能原地热切换现有 team。
4. 对高度确定且任务图不适合表达的剩余流程，可另行转为 Swarmflow；这不是自动回滚路径。

## 10. 开放问题 (Open Questions)

- [ ] 是否需要将临时 reviewer 的派发轮次绑定到投票调用，阻止旧 harness 的迟到调用写入新轮？
- [ ] 是否把 review dispatch/renudge/escalation/digest 的幂等键持久化，提供跨重启的 exactly-once 用户体验？
- [ ] 对旧版本已落库的 synthetic reviewer 未读消息，是否需要兼容清理？当前提醒走 steer。
- [ ] 是否将 binary/inspector 门禁阈值做成带版本的 task-level policy，而不是硬编码 `0.85`？
- [ ] 是否支持删除依赖边、显式 requeue 和 reopen，还是继续要求“取消旧节点 + 新建节点”以保护状态机简单性？
- [ ] 如何定义可接受的前置规划稳定度，并用任务重派率/改图率自动建议 autonomous、scheduled 或 Swarmflow？
- [ ] scheduled stale detection 何时与 autonomous 的 monotonic idle clock 对齐，并排除 `IN_REVIEW`？
- [ ] 修复 prompt/schema 漂移后，是否加入从中文/英文 prompt 抽取示例并自动过 ToolCard JSON Schema 的 CI 测试？
- [ ] `enable_task_verification=false` 时 scheduled update 应明确报错还是允许显式清空 reviewer？当前静默清空需要定案。
- [ ] 调度模式的效率目标应以 token、模型轮数、唤醒数还是端到端时间作为主 SLI？建议优先“非 owner 唤醒数=0”和“开工前工具步数”。

## 11. 评审记录 (Iteration Log)

| 轮次 | 日期 | 版本 | 评审人 | 结论 | 主要修改/讨论 |
|---|---|---|---|---|---|
| — | 2026-08-20 | 1 | @alan_cheng | draft | 基于 `openjiuwen/agent_teams@5055ed2a` 逆向当前实现；补齐自主模式与 Swarmflow 对比、任务图调度、临时 reviewer 门禁、代码测试和已知偏差 |

- 2026-11-09，按当前代码修订完成交接、成员通信和建队恢复说明，并补齐对应历史实施链接。原评审记录和验证基线保留。
- 2026-11-09，复核建图、改派、验证和成员唤醒，更新时序、投票条件及 reviewer 运行边界。

- 2026-11-09，本会话用户确认设计正文，并同意按当前代码已实现的范围归档。保留原审计基线、验证记录和已记载的实现边界。

## 12. 实现记录与偏差

### 12.1 实际实现

调度模式代码已经存在，本 SDD 是补录的追溯设计；本文按当前代码已实现的范围归档，历史实施和验证证据见关联 F。

核心实现演进：

| commit | 日期 | 代码事实 |
|---|---|---|
| `fd5c5c33e` | 2026-07-10 | 引入 scheduled dispatch runtime 与 review voting |
| `6262ffc4b` | 2026-07-14 | handoff 改为交付时模板渲染 |
| `1208ed1d6` | 2026-08-01 | scheduled reviewer 改为临时 harness |
| `9229d8762` | 2026-08-07 | review fail 返工/重规划与 reviewer 角色 |
| `5aad9c9c8` / `7e48843c2` | 2026-08-10 | reviewer feedback 接入 skill evolution rail 并下沉编排 |
| `5055ed2a` | 2026-08-17 | 本文审计基线 |

主要落点：

- `openjiuwen/agent_teams/agent/scheduling/scheduler.py`
- `openjiuwen/agent_teams/agent/coordination/kernel.py`
- `openjiuwen/agent_teams/agent/coordination/dispatcher.py`
- `openjiuwen/agent_teams/agent/coordination/handlers/task_board.py`
- `openjiuwen/agent_teams/agent/coordination/handlers/stale_task.py`
- `openjiuwen/agent_teams/schema/blueprint.py`
- `openjiuwen/agent_teams/schema/task.py`
- `openjiuwen/agent_teams/schema/status.py`
- `openjiuwen/agent_teams/tools/tool_factory.py`
- `openjiuwen/agent_teams/tools/tool_task.py`
- `openjiuwen/agent_teams/tools/task_manager.py`
- `openjiuwen/agent_teams/tools/database/task_dao.py`
- `openjiuwen/agent_teams/prompts/`
- `openjiuwen/agent_teams/workflow/engine/journal.py`（Swarmflow 对比）

### 12.2 与设计意图的偏差

相对于“Leader 只在必要时介入、验证流程由代码稳定控制”的目标，当前实现有以下未闭环点：

1. 临时 reviewer 的 task 没有纳入 scheduler lifecycle，pause/stop 不会取消它。
2. 无票重派与运行中 steer 已有实现。投票入口还没有绑定派发时的轮次。
3. review/digest/escalation 去重只在内存中，恢复后可能重复通知。
4. scheduled stale sweep 与新的 autonomous idle-clock 机制不一致。
5. 历史提示词中的 `action=reassign`、`status=pending` 和“内容更新自动 requeue”与工具入口不符。当前改派使用 `assignee`，状态范围见 §4.3.3。
6. 门禁算法已从历史“2/3”演变为角色分池，但旧说明未统一更新。
7. “任务图可调整”目前只支持增加依赖，不能删除边或重开终态，能力小于任意图编辑的概念表述。
8. scheduler 有日志但缺少系统性指标，尚不能直接证明低通信收益。

### 12.3 链接

#### 本次补齐的直接实施关联

- [F_55 原子建图与 depended_by 边界（F_20261107_1732_agent-teams-create-task-atomic-graph-and-depended-by-contract）](../../../features/agent_teams/F_55_create-task-atomic-graph-and-depended-by-contract.md)。见 §4.3.2。
- [F_82 未开工任务改派（F_20261107_1732_agent-teams-reassign-before-a-task-starts）](../../../features/agent_teams/F_82_reassign-before-a-task-starts.md)。见 §4.3.3 和 §4.4.5。
- [F_73 判断者角色拆分与弹性验证（F_20261107_1732_agent-teams-reviewer-role-split-and-flexible-verification）](../../../features/agent_teams/F_73_reviewer-role-split-and-flexible-verification.md)。见 §4.2.2 和 §4.4.4。
- [F_119 任务行完成交接（F_20261107_1732_agent-teams-scheduled-completion-handoff-via-note）](../../../features/agent_teams/F_119_scheduled-completion-handoff-via-note.md)。见 §4.4.3 和 §4.4.4。
- [F_126 可配置成员通信（F_20261107_1732_agent-teams-scheduled-member-peer-messaging）](../../../features/agent_teams/F_126_scheduled-member-peer-messaging.md)。见 §4.3.1 和 §4.4.3。
- [F_122 框架启动建队（F_20261107_1732_agent-teams-framework-bootstrapped-generic-team）](../../../features/agent_teams/F_122_framework-bootstrapped-generic-team.md)。见 §4.4.1。

#### 章节与背景引用

- [F_54「决策」](../../../features/agent_teams/F_54_reassign-via-revoke-event-and-one-active-claim.md#决策)记录定向撤销和工具侧单活跃检查的早期实施。该记录中的先释放再指派是历史流程；现行改派以 §4.4.5 的原子更新为准。
- [F_56「决策」](../../../features/agent_teams/F_56_task-level-signals-replace-member-cancel.md#决策)记录任务级信号与原子改派的实施，历史 `CLAIMED` 条件以 §4.4.5 的现行状态守卫为准。当前编辑送达机制见下列 F_129 章节。
- [F_84 创建任务后拉起成员](../../../features/agent_teams/F_84_task-creation-starts-members.md#2-快路径create_task-成功后拉起) 用于对照自主模式启动逻辑。调度模式走 §4.4.2 的定向扫描。
- [F_57 工具装配变体](../../../features/agent_teams/F_57_tool-variants-and-templated-descriptions.md#1-形态选择放在-all_tools-的构造期) 提供构造期工具选择的背景。当前通信变体见 §4.3.1。
- [F_59 早期状态机](../../../features/agent_teams/F_59_condition-named-task-state-machine-with-verify-gate.md#目标状态机)与 [早期 reviewer 验证设计](../../../features/agent_teams/F_59_condition-named-task-state-machine-with-verify-gate.md#reviewer-验证设计) 保留早期状态迁移与验证演进依据。当前任务状态见 §4.3.3，验证角色与结算见 §4.4.4。
- [F_73 反馈驱动 Skill 演进](../../../features/agent_teams/F_73_reviewer-feedback-skill-evolution-boundaries.md#3-外部信号复用标准演进管线) 说明验证反馈的下游用途。
- [F_129 修改送达](../../../features/agent_teams/F_129_task-revision-and-staleness.md#d3修改如何送达两种模式分工) 仅引用调度器向执行者推送最新版本的部分。挂起父任务的复核仍见 §13 所链子任务恢复设计。

#### 既有实施记录与审计基线

- [F_118 任务内联成员与退场（F_20261107_1732_agent-teams-task-scoped-member-lifetime）](../../../features/agent_teams/F_118_task-scoped-member-lifetime.md) 对应条件启用的成员登记与退场。
- [内联成员 worktree 隔离](../../../features/F_20261022_2319_inline-member-worktree-isolation.md) 对应 §4.4.7 的内联原生成员隔离及外部运行时拒绝。
- [F_62 调度运行时与早期验证投票](../../../features/agent_teams/F_62_scheduled-dispatch-runtime-and-review-voting.md) 对应调度扫描、定向交接与验证投票的历史实施；现行结算见 §4.4.4。
- [F_20261107_1732_agent-teams-scheduler-message-templating-and-delivery-render](../../../features/agent_teams/F_63_scheduler-message-templating-and-delivery-render.md) 对应调度模式交接消息按任务最新内容在交付时渲染的实现。
- 实现仓库：`openjiuwen-develop-re`
- 审计基线：`openjiuwen-develop-re@5055ed2ac3f7a7ed7b1b020a823814bd14ba5e05`
- 本地代码范围：`/Users/alan/Developer/PycharmProjects/openjiuwen-develop-re/openjiuwen/agent_teams`
- 未提供可公开访问的 PR URL；上表以 repo@commit 记录可追溯实现。

### 12.4 遗留与后续

优先级建议：

1. **正确性/契约：** 修复 prompt 与 ToolCard 漂移；核对 reviewer 投票轮次绑定和临时 harness 生命周期；明确验证关闭时的行为。
2. **恢复与完成性：** 持久化必要幂等键；确认/修复 synthetic reviewer unread；scheduled stale clock 对齐。
3. **可观测性：** 增加定向唤醒、Leader 注入、dispatch latency 和 review stall 指标。
4. **产品化：** 门禁 policy 配置化、任务图删除边/requeue 能力、基于任务稳定度的模式选择建议。

## 13. 参考与关联设计

- [Team 成员执行环境与交付](../D_member-paths-and-deliverables/design.md#52-原生成员-worktree) 维护调度内联原生成员复用的 worktree 登记、目录和团队级收尾。

- [Team 计划与成员审批](../D_plan-and-approval/design.md) 维护 Leader 初始规划与成员计划版本、快照及审批。

- [自主模式任务板与唤醒](../D_autonomous-task-board/design.md) 维护自主模式的看板过滤、完成交接和停滞自催。

- [调度成员子任务与父任务恢复](../D_subtask-resume/design.md) 补记调度成员拆分自己的当前任务、父任务挂起和恢复；成员入口不接受 Leader 的内联成员字段。
- SDD-0005（swarmflow-script-enhancement-and-cc-alignment）：Swarmflow 脚本形态与 Agent Team 对齐，是本文比较“任务图 vs. 脚本”规划载体的关联设计。
- `openjiuwen/agent_teams/agent/scheduling/AGENTS.md`：scheduler 与 coordination 的实现边界和不变量。
- `openjiuwen/agent_teams/workflow/AGENTS.md`：Swarmflow journal、脚本物化和 resume 约束。
- `openjiuwen/agent_teams/tools/AGENTS.md`：任务图、工具变体和消息投递规则；其中 reviewer 必须是真实成员的旧描述已被当前代码取代，本文按代码记录偏差。
- `tests/unit_tests/agent_teams/agent/test_team_scheduler.py`：调度和门禁主流程测试。
- `tests/unit_tests/agent_teams/test_review_voting.py`：review round、最新票和结算测试。
- `tests/unit_tests/agent_teams/test_dispatch_choice.py`、`test_verify_gate.py`、`tools/test_tool_variants.py`：模式与工具面测试。

### 实施归属补充

- [条件命名任务状态机 + 验证闸（设计稿，待评审）](../../../features/agent_teams/F_59_condition-named-task-state-machine-with-verify-gate.md)。条件命名的任务状态、验证角色和 `IN_REVIEW` 的早期实现。计划审批闸继续由计划与审批 D 分章维护。
- [基于 TASK_REVOKED 事件的任务改派 + 一成员一活跃认领](../../../features/agent_teams/F_54_reassign-via-revoke-event-and-one-active-claim.md)。定向撤销和工具侧单活跃约束的早期实现。改派提交顺序以 §4.4.5 的现行原子更新为准。
- [任务级信号取代 member 级 cancel（改派原子化 + 取消/编辑轻量化）](../../../features/agent_teams/F_56_task-level-signals-replace-member-cancel.md)。任务级取消、改派事件及原子换人。历史 `CLAIMED` 状态守卫已演进，编辑版本送达由任务修订 D 维护。
- F_57 第 3 项的原子落库及回归证据已并入 [F_55 原子建图](../../migration-references.md#ref-b3be83484df9afd1)。

当前实现入口 [status.py](../../../../../openjiuwen/agent_teams/schema/status.py) · [task_manager.py](../../../../../openjiuwen/agent_teams/tools/task_manager.py) · [task_dao.py](../../../../../openjiuwen/agent_teams/tools/database/task_dao.py) · [tool_task.py](../../../../../openjiuwen/agent_teams/tools/tool_task.py)。

### 关联设计补充

- [Team 任务修订与过期复核](../D_task-revision/design.md)。

<a id="related-bugfix-records"></a>
## 相关修复记录

以下 B 仅关联各条列明的现有机制修复，独立于直接实施 F 清单；不改变 F/P 归属、设计生命周期或历史审批与验证结论。

- [看板清空的收尾提示让 leader 停止建任务，且之后再清空不再提示](../../migration-references.md#ref-2f156f1c2706ca1e)（B_20261107_1702_agent-teams-all-done-prompt-stalls-remaining-work）：调度模式的看板收尾、重新开板后的收尾复位及晚到清空事件复查。
- [autonomous 团队的 leader 照着共享文案向 create_task 传 `member`，字段被静默丢弃、任务无主落板](../../migration-references.md#ref-394154ee747e41aa)（B_20261107_1702_agent-teams-autonomous-create-task-inline-member-leak）：内联成员的调度模式边界、schema 与文案随能力门控，以及禁用时在写库前明确拒绝。
- [调度模式：改派一个已开工的任务给尚未启动的成员后，新 owner 永远收不到交接](../../migration-references.md#ref-0cb2ecb3980310db)（B_20261107_1702_agent-teams-scheduled-reassign-active-task-handoff-gap）：活跃任务当前承担者缺少持久开工交接时补发，并按需启动成员。
- [任务派给已退役的任务级成员后整夜无人执行](../../migration-references.md#ref-11681dcc100c2add)（B_20261107_1702_agent-teams-task-assigned-to-retired-member-stalls）：任务型成员退场、退役负责人校验、开工与交接扫描跳过及有限升级。
