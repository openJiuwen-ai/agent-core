---
id: D-20261109-2345-member-startup
type: D
title: Team 成员登记与启动
slug: member-startup
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-09'
updated: '2026-11-09'
archived-date: '2026-11-09'
domain: core
modules:
- agent-teams
tags: [team-members, expert-template, startup]
scope: Agent Teams 的专家成员登记、配置快照、自主模式按需启动与首启输入
related:
- SDD-0015
- D-20261109-1717-autonomous-task-board
- D-20261109-2248-runtime-lifecycle
- D-20261109-2328-message-delivery
files: []
path_topic: member-startup
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
related_sources:
- id: jiuwenswarm/team_expert_group_manifest_design
  path: ../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/team_expert_group_manifest_design.md
---

# Team 成员登记与启动

## 1. 设计定位与阅读说明

Leader 可以先登记成员，等到有任务或消息时再启动。专家成员还需保留登记时选定的模板能力，便于启动或恢复时重建相同配置。本文按现行代码区分三个步骤。登记保存成员与配置，启动建立运行时与订阅，模型输入由真实消息或任务通知驱动。

## 2. 背景、目标与范围

成员入册后可能暂时没有工作。自主模式下，创建未指派任务后，符合条件的未启动成员需要能参与认领，Leader 也需要在轮末补查仍未启动的成员。专家能力按登记时的配置使用，避免模板升级后恢复成另一套配置。

本文覆盖专家模板解析与快照、通用成员启动、创建任务后的启动尝试、Leader 轮末补偿及常规首启输入。调度模式的定向开工、条件启用的内联成员和退场规则由[任务图调度 D](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md)维护。任务通知、首次巡视及自催由[自主任务板 D](../D_20261109_1717_autonomous-task-board/design.md)维护。团队级完成判定与流式空闲标记由[空闲与完成 D](../D_20261109_2248_runtime-lifecycle/design.md#54-团队空闲完成与自动暂停)维护。

## 3. 设计约束、假设与待决问题

- 团队名册行保存登记字段、生命周期状态和专家配置。Leader 持有启动回调，成员行上的状态转换协调并发启动。
- 成员公开描述和私有提示词各有消费入口。运行时启动沿用当前队列、邮箱与任务巡视机制。
- 模块关系见 [Agent Teams 概览](../../../architecture/agent-teams/overview.md)和[架构](../../../architecture/agent-teams/architecture.md)。现行契约见[成员与流式输出 S](../../../specs/agent_teams/S_05_member-spawn-and-stream.md)及[团队工具 S](../../../specs/agent_teams/S_08_team-tools-contract.md)。快照内引用的资源文件须可用，现有范围内无新增接口。

## 4. 总体方案与设计取舍

| 阶段 | 责任 | 结果 |
| --- | --- | --- |
| 成员登记 | 工具解析成员参数或专家模板，后端写入名册。 | 常规 AI 成员初始为 `UNSTARTED`。专家成员行同时保存模板引用和能力快照。 |
| 按需启动 | 自主模式建图成功后尝试启动，Leader 轮末补偿。 | 启动路径用原子状态转换认领成员，启动回调构造运行时并建立订阅。 |
| 输入投递 | 启动后的邮箱和任务巡视按当前模式投递工作。 | 空 query 跳过首轮用户输入，成员从真实消息、任务提醒或适用的恢复路径继续。 |

- **登记时固化专家配置。** 启动读取成员行，避免在每次启动时重新定位专家包或选择最新模板。能力快照仍引用包内文件，保留资源依赖。 [F_125 的取舍](../../../features/agent_teams/F_125_team-expert-catalog-and-spawn.md#决策)
- **建图和启动分别结算。** 自主任务已经写入后，再尽力启动成员。启动失败仍保留任务，轮末补偿可再次尝试。 [F_84 的方案](../../../features/agent_teams/F_84_task-creation-starts-members.md#方案)

## 5. 详细设计

### 5.1 成员登记与专家模板快照

`spawn_teammate` 通过共享登记入口建立常规成员行。专家目录提供 `view_experts`、`view_expert_groups` 和 `spawn_expert`。解析专家时，已经装配进当前 Team 的绑定组成员优先复用该配置。其他专家根据请求从目录定位单专家包或专家组，再加载相应模板。组的 Leader 入口拒绝作为队友登记。 [成员登记](../../../../../openjiuwen/agent_teams/tools/tool_member.py) · [专家目录和解析](../../../../../openjiuwen/agent_teams/tools/tool_expert.py)

浏览已安装的专家或专家组时，只读取目录展示所需的 manifest 卡片。单专家的清单和详情经 `read_agent_template_card` 读取，专家组卡片读取组和成员的 manifest；这些入口不加载人设、工具或技能内容。按未装配的模板登记成员时，单专家通过 `aload_agent_template_package` 读取并校验完整模板，并读取卡片的版本与显示名；专家组通过组加载器取得成员模板。异步卡片及单模板加载在工作线程复用各自的同步实现。Team 用共享的 `render_prompt_content` 渲染模板人设各段，再由登记流程保存私有提示词和能力快照。通用装配边界见[Harness 装配 D 的资源加载小节](../D_20261113_0933_agent-assembly/design.md#agenttemplate-卡片与资源加载)，接口和错误契约见[资源包规约](../../../specs/harness/S_13_resources-packages.md)。 [单专家目录](../../../../../openjiuwen/agent_teams/tools/tool_expert.py) · [专家组卡片](../../../../../openjiuwen/agent_teams/experts/agent_group.py) · [人设渲染](../../../../../openjiuwen/agent_teams/experts/template_member.py)

`spawn_expert` 将调用方补充的描述和私有要求追加到模板对应字段。原生专家复用 `register_teammate`，外部 CLI 专家复用外部成员登记并校验团队声明的后端类型。登记结果保存公开 `desc`、已渲染的私有 `prompt`，以及 `options.agent_template` 中的引用、版本和能力快照。快照序列化时清空 `prompt_sections`，私有提示词单独保存在成员行。外部专家先合并团队声明的 CLI 配置与模板配置，再把合并结果随成员行持久化。登记写入名册后返回，实际运行时由启动入口创建。 [专家登记](../../../../../openjiuwen/agent_teams/tools/tool_expert.py) · [模板快照](../../../../../openjiuwen/agent_teams/experts/template_member.py) · [团队后端](../../../../../openjiuwen/agent_teams/tools/team.py)

启动或重启时，`SpawnManager.build_context_from_db()` 从成员行读回快照。若蓝图已为该成员提供专用 Agent spec，直接使用该 spec。否则按角色选当前基础 spec，再应用已保存的专家快照，并合入快照引用的技能名称。外部 CLI 启动配置按预定义成员配置、成员行的模板配置、团队声明的后端配置依次选择。快照保留登记时的模板能力，模型引用仍由运行时用当前配置解析。工具、技能或 rail 文件由运行环境提供，包目录被物理删除时，挂载缺失资源会失败。 [成员配置读回](../../../../../openjiuwen/agent_teams/agent/spawn_manager.py) · [Agent spec 解析](../../../../../openjiuwen/agent_teams/agent/agent_configurator.py) · [外部 CLI 启动](../../../../../openjiuwen/agent_teams/spawn/external_cli_spawn.py)

NativeHarness 在首次准备时先初始化基础 Rail，再从 DeepAgentSpec 读取可序列化的 AgentTemplate 快照。它复用 DeepAgent 的模板加载与绑定入口，完成后才允许模型调用。同一实例准备成功后不重复挂载。成员重建沿用已保存的快照。 [NativeHarness 准备](../../../../../openjiuwen/agent_teams/harness/native_harness.py) · [模板加载](../../../../../openjiuwen/harness/deep_agent.py)

### 5.2 自主模式的启动触发与轮末补偿

自主模式 `TaskCreateTool` 在整批任务建图成功后调用 `autostart_unstarted()`。该入口仅由持有启动回调的 Leader 后端执行，尝试启动符合条件的 `UNSTARTED` 成员，包括可参与认领未指派任务的常驻成员。没有未完成任务的任务型成员默认跳过。定向消息和广播可通过各自的投递路径带来启动需求，收件语义见[消息投递 D](../D_20261109_2328_message-delivery/design.md)。 [建图与启动](../../../../../openjiuwen/agent_teams/tools/tool_task.py) · [启动入口](../../../../../openjiuwen/agent_teams/tools/team.py)

`startup_member()` 通过数据库 CAS 将 `UNSTARTED` 转为 `STARTING`，成功认领的一方调用启动回调。未认领到的调用直接返回 `False`。启动回调抛出普通异常时，只在状态仍为 `STARTING` 时尝试回滚至 `UNSTARTED`，再传播异常。协程取消会直接传播；首启回调取不到运行上下文时会提前返回，两者均不触发这条异常回滚。回调返回后尝试发布成员启动事件，发布失败只记日志。批量启动逐个处理，回调异常会中止当前遍历。建图工具捕获该异常，已写入的任务仍可查询。 [并发启动与回滚](../../../../../openjiuwen/agent_teams/tools/team.py) · [数据库状态转换](../../../../../openjiuwen/agent_teams/tools/database/member_dao.py)

Leader 轮末正常进入空闲时，由 `_reconcile_member_startup()` 聚合检查任务板。存在非终态任务才再次调用共享启动入口，查询或启动异常记录后返回。正常收尾路径先处理邮箱唤醒，再等待启动补偿回调返回，最后调用完成评估回调。补偿覆盖临时和持久 Leader；轮末立即入队 `POLL_TASK` 的分支只对持久 Leader 生效。团队已清理或成员已请求退出时直接关流。公开 `team.idle` 标记有自己的成员静止和看板判据。调度任务的定向开工仍由 Scheduler 管理。 [轮末补偿](../../../../../openjiuwen/agent_teams/agent/team_agent.py) · [轮末顺序](../../../../../openjiuwen/agent_teams/agent/stream_controller.py)

### 5.3 首启输入与成员身份上下文

常规成员首启由 `_on_teammate_created()` 构建运行上下文，并传 `initial_message=None`。重启同样传空首启消息。进程内和外部 CLI 包装把空首启消息变成空 query。成员正常启动协调并订阅。空 query 跳过首轮用户输入入队，运行入口先安排邮箱轮询，再安排适用的首次任务巡视。巡视入队排除 Leader，自主模式的成员处理器可发现启动前已经存在的待办。邮箱有真实消息或巡视发现可处理工作时，由相应处理器提交输入。已有轮次的恢复由各自的运行时路径处理。 [首启与首轮门控](../../../../../openjiuwen/agent_teams/agent/team_agent.py) · [重启](../../../../../openjiuwen/agent_teams/agent/spawn_manager.py) · [进程内输入](../../../../../openjiuwen/agent_teams/spawn/inprocess_spawn.py) · [外部 CLI 输入](../../../../../openjiuwen/agent_teams/spawn/external_cli_spawn.py)

公开 `desc` 用于名册等面向其他成员的展示。私有 `prompt` 由 `TeamContextTracker` 读取并渲染为该成员的身份上下文。当前成员行有非空私有提示词时，身份上下文优先使用该值，包括工作区演进后的内容。原生 TeamPolicyRail 优先注册运行时上下文附件，附件入口不可用时可折入消息历史。外部 CLI 路径将上下文折入后续真实消息。成员身份信息与触发新一轮的任务输入各自维护。历史上曾将私有 prompt 用作首启 query，之后移出该路径。对应章节见第 11 节。 [成员身份上下文](../../../../../openjiuwen/agent_teams/team_context.py) · [原生 Team Policy Rail](../../../../../openjiuwen/agent_teams/rails/team_policy_rail.py) · [外部 CLI 上下文](../../../../../openjiuwen/agent_teams/spawn/external_cli_spawn.py)

## 6. 影响面与实施设计

| 实施单元 | 责任与依赖 | 验证入口 |
| --- | --- | --- |
| 专家登记与快照 | 解析模板、登记成员并保存启动配置，启动由成员行重建。 | V-01 |
| 启动认领与补偿 | 任务成功后尝试启动，Leader 轮末检查补偿，CAS 协调竞争。 | V-02、V-03 |
| 首启和恢复输入 | 协调启动、空 query 门控、邮箱和任务巡视以及身份上下文各自执行。 | V-04 |

沿用现有工具、名册和启动契约。正文按当前实现复核，历史实施与验证证据保留在关联 F。

## 8. 验证设计与通过条件

| 编号 | 操作与通过条件 | 验证入口 |
| --- | --- | --- |
| V-01 | 浏览专家时核对只读取卡片，登记时核对完整模板解析。从绑定专家组或已安装模板登记成员。检查 `UNSTARTED` 状态、公开和私有字段、模板快照与外部配置。更新模板后按成员行重建。缺失快照所引用的工具文件时，挂载给出明确失败。 | [专家登记与快照用例](../../../../../tests/unit_tests/agent_teams/tools/test_tool_expert.py) · [模板卡片用例](../../../../../tests/unit_tests/harness/resources/test_template_card.py) |
| V-02 | 自主模式创建有指派或无指派的任务，检查建图成功后启动符合条件的成员。注入启动回调异常，检查已创建任务仍可查。建图失败时跳过工具触发的启动。 | [建图与启动用例](../../../../../tests/unit_tests/agent_teams/tools/test_tool_task.py) |
| V-03 | 对同一未启动成员重复发起启动，核对仅认领成功者调用回调，回调抛出普通异常且状态仍为 `STARTING` 时回滚，可再次尝试。Leader 轮末遇到有非终态任务的看板先补偿。持久 Leader 随后请求立即完成评估，临时 Leader 的补偿同样可执行。空板跳过补偿。 | [成员状态用例](../../../../../tests/unit_tests/agent_teams/test_team.py) · [轮末补偿用例](../../../../../tests/unit_tests/agent_teams/agent/test_member_startup_reconcile.py) |
| V-04 | 用非空私有 prompt 登记成员，核对常规首启和重启仍传空初始消息。空 query 跳过首轮用户输入，真实待办按邮箱或任务巡视投递，身份内容只进入相应成员的上下文。 | [运行周期用例](../../../../../tests/unit_tests/agent_teams/test_team_agent_coordination.py) |

## 9. 设计风险与已知限制

专家快照保留模板配置，挂载时仍需访问快照引用的文件。任务建图与成员启动分别完成，Leader 轮末补偿依赖后续有一次可执行的轮末回调。批量启动的返回名单会包含本次已尝试、但并发认领未成功的成员，实际启动以成员状态和运行时为准。

## 10. 按日期记录的评审与设计修订

草案按已确认的补建范围整理。

- 2026-11-09，本会话用户确认设计正文，按当前代码已实现的范围归档。实施与历史验证依据见第 11 节。

## 11. 参考与交接

- jiuwenswarm 的专家组 Manifest 消费与成员配置快照见[Team 专家团 Manifest D](../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/team_expert_group_manifest_design.md)。


直接实施记录及历史验证证据

- [F_125 专家目录与成员登记](../../../features/agent_teams/F_125_team-expert-catalog-and-spawn.md)
- [F_81 AgentTemplate 快照加载](../../../features/agent_teams/F_81_agent-template-snapshot-loading.md) 对应成员重建时的快照解析、基础 Rail 初始化和模板热挂载。
- [F_84 创建任务后启动与轮末补偿](../../../features/agent_teams/F_84_task-creation-starts-members.md)
- [spawn 只在首启注入初始消息，recover/resume 不再自动 send](../../../features/agent_teams/F_33_spawn-first-start-message-injection.md)。首启占位符移除、空 query 门控与重启避免重放。将私有 prompt 作为首启 query 属于历史阶段，当前使用身份上下文。
- F_33 的[「关键洞察」](../../../features/agent_teams/F_33_spawn-first-start-message-injection.md#关键洞察消除特殊情况)和[「决策」第 1–3 项](../../../features/agent_teams/F_33_spawn-first-start-message-injection.md#决策)说明占位消息撤除、空 query 门控与恢复时避免重放的沿革。首启注入私有 prompt 属于当时的实现。

章节背景与消费侧引用

- [F_22 AgentTemplate 卡片与异步加载器](../../../features/harness/F_22_agent-template-card-and-async-loader.md#决策) 曾直接登记在本设计，现归[Harness 装配 D 的资源加载小节](../D_20261113_0933_agent-assembly/design.md#agenttemplate-卡片与资源加载)。Team 的消费范围见 §5.1。目录浏览读取卡片，按需从磁盘登记时加载完整模板、渲染人设并固化配置快照。已装配进绑定组的成员登记时复用已有配置和快照。
- F_49 的[「决策」第 1、5 项](../../../features/agent_teams/F_49_member-desc-prompt-split-and-spec-unification.md#决策)说明 `desc` 与 `prompt` 的用途区分，以及 DB 私有 prompt 移出首启消息。现行注入位置见 §5.3。

历史记录引用 swarm-design-docs 的 `SDD-0032`。当前检出与本地 Git 历史中未找到原设计正文，本 D 按现行代码与已保存的 F 梳理设计。 本地合入 `9ad4b9837` 的主题包含 `SDD-0032`，并包含 F_22 对应的卡片加载提交 `e896b9e3f` 与 F_125 对应的专家目录提交 `6f70f6b74`。

后续若调整登记快照、按需启动或首启输入，按第 6 节的责任边界和第 8 节的通过条件核对，实际实施与验证记录归关联 F。

### 实施归属补充

F_33 是本 D 的直接历史实施，章节链接用于定位其占位消息撤除、空 query 门控和重启避免重放，不再列为纯背景。F_22 卡片加载继续归 Harness 装配 D，F_49 身份上下文继续归成员身份与上下文 D；它们在本 D 仅作章节背景与消费侧引用。旧私有 prompt 首启输入及其历史验证不改写。

当前实现入口 [team_agent.py](../../../../../openjiuwen/agent_teams/agent/team_agent.py) · [spawn_manager.py](../../../../../openjiuwen/agent_teams/agent/spawn_manager.py)。


## 关联口径收敛前原文（2026-11-19）

以下保留调整前的引用分类与原句；仅收敛阅读口径，未改变 F 的唯一所属 D、历史实施事实或原验证记录。

<details>
<summary>查看调整前原文</summary>

`````markdown
- F_33 的[「关键洞察」](../../../implementation-records/F_agent-teams_member-startup_spawn-first-start-message-injection_20260605.md#关键洞察消除特殊情况)和[「决策」第 1–3 项](../../../implementation-records/F_agent-teams_member-startup_spawn-first-start-message-injection_20260605.md#决策)说明占位消息撤除、空 query 门控与恢复时避免重放的沿革。首启注入私有 prompt 属于当时的实现。
- F_49 的
`````

`````markdown
### 实施归属补充

- [spawn 只在首启注入初始消息，recover/resume 不再自动 send](../../../implementation-records/F_agent-teams_member-startup_spawn-first-start-message-injection_20260605.md)。首启占位符移除、空 query 门控与重启避免重放。将私有 prompt 作为首启 query 属于历史阶段，当前使用身份上下文。
`````

</details>

<a id="related-bugfix-records"></a>
## 相关修复记录

以下 B 仅关联各条列明的现有机制修复，独立于直接实施 F 清单；不改变 F/P 归属、设计生命周期或历史审批与验证结论。

- [单分支仓库的 worktree 基线失效导致调查成员未启动](../../../bugfix/agent_teams/B_08_single-branch-worktree-startup-failure.md)（B_20261107_1702_agent-teams-single-branch-worktree-startup-failure）：成员启动失败的 Leader 通知、失败周期去重，以及普通异常下仍受 STARTING 状态 CAS 保护的回滚尝试。
- [任务派给已退役的任务级成员后整夜无人执行](../../../bugfix/agent_teams/B_10_task-assigned-to-retired-member-stalls.md)（B_20261107_1702_agent-teams-task-assigned-to-retired-member-stalls）：批量启动跳过无任务的任务型成员，以及定向消息的启动与恢复入口。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../bugfix/B_20261026_single-branch-worktree-startup-failure.md#bugfix-design-association`
- `../../../bugfix/B_20261028_task-assigned-to-retired-member-stalls.md#bugfix-design-association`


### 可读的旧格式关联原稿

这些原稿保持原文件形态，以直接链接定位。

- [jiuwenswarm/team_expert_group_manifest_design](../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/team_expert_group_manifest_design.md)
