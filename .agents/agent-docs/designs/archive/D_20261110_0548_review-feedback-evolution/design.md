---
id: D-20261110-0548-review-feedback-evolution
type: D
title: Team 审核反馈与 Skill 演进
slug: review-feedback-evolution
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-10'
updated: '2026-11-10'
archived-date: '2026-11-10'
domain: core
modules:
- agent-teams
- agent-evolving
- harness
tags:
- review-feedback
- skill-evolution
- approval
scope: Team 审核失败事实、成员轨迹归因、团队汇总及审批
related:
- D-20261110-0548-skill-visibility
- SDD-0015
files: []
module_note: 归属 Team 调度反馈闭环，Agent Evolving 负责归因策略，Harness 负责 Rail 演进与审批。
path_topic: review-feedback-evolution
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team 审核反馈与 Skill 演进

## 1. 设计定位与阅读说明

调度模式的失败审核可为 Team Skill 提供改进证据。设计把失败结算、归因、团队终态汇总和审批分开维护。本文根据现有代码和审核反馈版 F_73 补记已实现边界。Reviewer 角色、投票和任务状态转换由任务图调度 D 维护。

## 2. 背景、目标与范围

失败审核通常先驱动执行者返工。只有轨迹和可复用指导能证明问题与某个 Skill 有关时，失败反馈才进入已有 Skill 演进。缺少能力的重复模式可进入新建提案。执行者失误、归因失败以及证据不足的反馈保留原有任务处理方式。

范围从已结算的失败轮次开始，到团队终态提交演进或创建请求为止。任务事实由调度与数据层维护。Skill 单库和可见性规则由 [Team Skill 单库与可见性](../D_20261110_0548_skill-visibility/design.md) 维护。

## 3. 设计约束、假设与待决问题

- [Agent Teams 概览](../../../architecture/agent-teams/overview.md)、[架构](../../../architecture/agent-teams/architecture.md)和[调度运行 S](../../../specs/agent_teams/S_22_scheduling-runtime.md)定义 Team 侧职责及可选回调的时机。
- 宿主通过挂载并配置的团队演进 Rail 启用归因，复用已有宿主事件和审批入口。创建提案还依赖挂载的创建 Rail 和该 Rail 的自动触发开关。
- 归因证据取自已挂载团队 Rail 的轨迹，审批和实际持久化沿用既有演进管线。

## 4. 总体方案与设计取舍

```mermaid
flowchart LR
    Scheduler[调度器] -->|失败轮次| Coordinator[团队 Rail 的反馈协调器]
    Scheduler -->|看板终态后收尾| Coordinator
    Trajectory[团队轨迹] --> Attribution[投影成员轨迹并归因]
    Coordinator --> Attribution
    Attribution --> Observations[进程内观察]
    Observations --> Aggregation[按 Skill 或模式汇总]
    Aggregation --> Evolution[已有 Skill 演进管线]
    Aggregation --> Creation[新 Skill 创建提案]
    Creation --> Approval[既有宿主审批]
```

箭头表示事实、证据和候选的交接。失败轮次的观察先累积，终态回调再消费本次未汇总的观察。

| 取舍 | 依据与代价 |
| --- | --- |
| 调度器只投递事实 | 失败回调在后台处理，任务返工可以继续。终态回调等待已在途的失败回调，避免最后一轮反馈漏进下一批。 |
| 模型归因后由确定性规则放行 | 模型能区分 Skill 缺陷与执行者失误，读取证据、目标名称、指导和置信度约束决定是否保留。低证据覆盖率会减少可演进案例。 |
| 团队终态统一处理 | 同一 Skill 的多个任务观察合成一次演进输入。现有 Skill 复用标准审批或自动保存，新 Skill 先进入已有确认链路。逐任务创建成员演进 Rail 和直接写演进文件的方案会把治理拆散，历史取舍见 F_73。 |

## 5. 详细设计

### 5.1 失败结算与终态回调

`TeamScheduler` 只在可用的 `TeamSkillEvolutionRail` 开启反馈归因时交付非空失败反馈。它按 `(task_id, review_round)` 去重，在后台传递团队、会话、任务、轮次、执行者和反馈。payload 只承载调度事实。失败回调异常记录日志，不回滚结算，也不阻塞返工。

本地完成摘要路径根据看板计数触发收尾，`TASK_LIST_DRAINED` 入口在任务管理器可用时复查是否仍有未终态任务。终态反馈派发先置位，再等待已在途的归因任务，随后查找 Rail 并调用 `finalize_review_feedback()`。看板重开会重新启用收尾摘要。终态反馈有独立标记，由 Scheduler 的 `activate()` 重置，单次激活内再次清空看板不会重派终态反馈。派发标记、协调器观察和游标属于运行态，任务状态和票据仍以数据库为准。[调度回调实现](../../../../../openjiuwen/agent_teams/agent/scheduling/scheduler.py)

### 5.2 成员证据与归因

`ReviewFeedbackEvolutionCoordinator` 从团队 Rail 获取会话及团队范围内的轨迹，再按 assignee 投影成员 span。单任务归因使用该成员的工具调用证据，团队汇总调用可使用完整团队轨迹。当前实现按任务、轮次和反馈去重，串行归因以维持重复模式证据的顺序。

| 归因情形 | 放行条件与结果 |
| --- | --- |
| 已有 Skill 的问题 | 目标 Skill 必须有该成员工具调用证据支持。归因器接受参数中匹配到的 `SKILL.md` 读取路径，或参数里带有该 Skill 名的 `skill_tool` 调用。指导须可复用且目标明确，并达到协调器的置信度门槛。通过后只保留待汇总观察。安装名单、模型自述和工具结果不能单独充当读取证据。 |
| 执行者失误 | 可判为执行失败，协调器不生成 Skill 演进信号。 |
| 缺失 Skill 的重复模式 | 保存达到置信度门槛且带可复用指导的观察。协调器将指导转小写并归一为模式键，只接受其他任务中键相同的证据。归因器还须给出 `suggest_new_skill`，才进入待提交的创建候选。同一任务的多轮反馈不能替代跨任务证据。 |
| 输入、证据或归因无效 | 跳过对应演进路径，保留已有任务结算。 |

[归因上下文与放行规则](../../../../../openjiuwen/agent_evolving/signal/review_feedback.py) · [协调器](../../../../../openjiuwen/agent_teams/agent/scheduling/review_feedback_evolution.py)

### 5.3 团队汇总与标准演进管线

协调器持有团队汇总锁，按游标取得尚未汇总的观察。仅将库中仍存在的目标 Skill 纳入已有 Skill 分组。每组通过挂载的团队演进 Rail 调用 `evolve_from_external_signals()`。该入口校验目标唯一、可用且符合 Skill 类型约束，复用同一并发闸、优化器、经验处理与持久化流程。自动保存开启时按原策略处理，否则发出标准审批请求。某一 Skill 组的演进异常会记录日志，其余组仍可处理。汇总正常走完时，两类观察的游标都推进到本批快照末尾，已捕获的单组失败也随本批消费。若已有 Skill 观察待处理但团队演进 Rail 缺失，协调器提前返回并保留游标。

单个任务的反馈不会触发成员私有目录写入，也不会为该成员临时创建演进 Rail。该职责边界同时见 [F_79 的 D7](../../../features/agent_teams/F_79_team-scoped-skill-library-and-visibility.md#d7演进-rail-不再落在成员私有目录)。[团队汇总](../../../../../openjiuwen/agent_teams/agent/scheduling/review_feedback_evolution.py) · [标准信号入口](../../../../../openjiuwen/harness/rails/evolution/skill_evolution_rail.py)

### 5.4 新 Skill 提案与审批

重复模式由协调器合并后交给已挂载的 `TeamSkillCreateRail`。创建 Rail 检查自动触发开关、重复键和至少两条去重后的证据，将请求交回团队演进 Rail 的已有宿主审批通道。审批之前只登记待处理提案。拒绝时移除提案。接受时，创建 Rail 生成后续提示，由团队演进 Rail 按请求 ID 暂存。宿主调用 `pop_approval_continuation()` 取出提示并交给 Leader。jiuwenswarm 的团队审批适配器用对应会话的 `TeamManager.interact()` 投递，投递失败记录日志。实际创建仍由已有 Skill 创建能力执行。[创建提案](../../../../../openjiuwen/harness/rails/skills/team_skill_create_rail.py) · [审批转发与处理](../../../../../openjiuwen/harness/rails/evolution/team_skill_evolution_rail.py)

## 6. 影响面与实施设计

| 实施单元 | 职责及依赖 | 验证 |
| --- | --- | --- |
| 失败与终态出口 | 调度器投递失败事实、等待在途任务并隔离回调异常 | V-01 |
| 成员归因与团队汇总 | 依赖成员 span、可验证的 Skill 读取、归因门槛与团队演进 Rail | V-02、V-03 |
| 新 Skill 确认 | 依赖创建 Rail、跨任务重复证据和宿主审批入口 | V-04 |

## 7. 兼容与迁移

沿用任务图、票据、调度事件和现有审批接口。任务图调度 D 的审核反馈章节链接继续用于说明反馈出口。旧成员私有目录的方案及其调整保留在历史 F，当前方案由团队汇总路径承接。审核反馈版 F_73 第 5 项把同类分组交给宿主。当前 Core 协调器已按归一化指导键匹配跨任务证据，宿主继续负责审批与投递。[任务图调度 D](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md)

## 8. 验证设计与通过条件

| 编号 | 场景与通过条件 | 验证入口 |
| --- | --- | --- |
| V-01 | 对同一失败轮次重复结算，并让最后一条归因延迟或报错。核对每轮派发上限、失败隔离和终态等待。看板重开可重发收尾摘要，终态反馈在调度器重新激活后才允许再次派发。 | [调度测试](../../../../../tests/unit_tests/agent_teams/agent/test_team_scheduler.py) · [调度运行 S](../../../specs/agent_teams/S_22_scheduling-runtime.md) |
| V-02 | 比较真实读取、仅安装、自述、目标不匹配、低置信度及执行者失误。只有符合策略且证据充分的 Skill 归因形成演进观察。 | [归因测试](../../../../../tests/unit_tests/agent_evolving/signal/test_review_feedback.py) · [协调器测试](../../../../../tests/unit_tests/agent_teams/agent/test_review_feedback_evolution.py) |
| V-03 | 汇总多任务对同一 Skill 的反馈，再触发一次收尾。核对按 Skill 聚合、游标去重以及标准审批或自动保存选择。 | [协调器测试](../../../../../tests/unit_tests/agent_teams/agent/test_review_feedback_evolution.py) |
| V-04 | 比较同任务重复、不同任务的匹配模式、缺创建 Rail 或关闭自动触发，并验证接受、拒绝。只有合资格的跨任务证据进入审批，接受后产生可由宿主按请求 ID 取出的后续提示。 | [协调器测试](../../../../../tests/unit_tests/agent_teams/agent/test_review_feedback_evolution.py) · [创建 Rail 测试](../../../../../tests/unit_tests/harness/test_team_skill_create_rail.py) · [父 Rail 审批测试](../../../../../tests/unit_tests/harness/rails/evolution/test_team_skill_rail.py) |

## 9. 设计风险与已知限制

缺失成员轨迹或缺少读取证据时，已有 Skill 演进不会继续。当前实现先将结构化工具参数序列化为 JSON，再匹配路径。Windows 反斜杠在 JSON 中被转义时，文件读取和 shell 读取可能漏识别，现有 Windows 路径用例可复现。正斜杠路径与具名 `skill_tool` 分支可正常识别。归因和汇总状态保存在当前进程，不提供跨进程重放。终态汇总等待在途归因，归因用时会影响汇总开始时间。宿主接收审批请求后的实际处理由既有审批入口负责。

## 10. 按日期记录的评审与设计修订

2026-11-10 按本会话确认的补建范围整理草案。历史实施与验证记录见审核反馈版 F_73。

2026-11-10 本会话用户确认正文，按当前代码已实现的范围归档。

## 11. 参考与交接

- 直接实施和历史验证见 [F_73 Reviewer Feedback 驱动的 Skill 演进（F_20261107_1732_agent-teams-reviewer-feedback-skill-evolution-boundaries）](../../../features/agent_teams/F_73_reviewer-feedback-skill-evolution-boundaries.md)。
- [Team Skill 单库与可见性](../D_20261110_0548_skill-visibility/design.md)维护库、授权和运行时视图。[任务图调度 D](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md)维护任务状态、验证和反馈出口。
- 后续调整轨迹证据、归因或审批时，按第 6 节的职责和第 8 节的通过条件核对。实施经过和验证结果留在对应 F。
