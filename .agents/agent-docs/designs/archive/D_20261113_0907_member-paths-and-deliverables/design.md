---
id: D-20261113-0907-member-paths-and-deliverables
type: D
title: Team 成员执行环境与交付
slug: member-paths-and-deliverables
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-13'
updated: '2026-11-13'
domain: core
modules:
- agent-teams
tags: []
scope: Team 成员路径、worktree、工具审批与共享交付
supersedes: D-20261111-1704-member-execution-boundaries
related:
- SDD-0011
files:
- openjiuwen/agent_teams/agent/agent_configurator.py
- openjiuwen/agent_teams/team_workspace/rails.py
- openjiuwen/agent_teams/team_context.py
- openjiuwen/agent_teams/spawn/external_cli_spawn.py
- openjiuwen/harness/schema/build_context.py
- openjiuwen/harness/deep_agent.py
- openjiuwen/agent_teams/worktree/lifecycle.py
- openjiuwen/agent_teams/rails/team_permission_rail.py
- openjiuwen/agent_teams/security/narrowing.py
- openjiuwen/agent_teams/tools/tool_member.py
- openjiuwen/agent_teams/tools/team.py
- openjiuwen/agent_teams/agent/coordination/handlers/message.py
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-11-13'
  basis: 本会话用户确认按 agent-core 已实现范围归档；归档日期为本次管理操作，不补录历史审批或验收，原实施和验证记录保留其历史基线。
path_topic: member-paths-and-deliverables
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
related_sources:
- id: jiuwenswarm/team_permission_design
  path: ../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/team_permission_design.md
- id: jiuwenswarm/team_worktree_isolation_agenttool_cn
  path: ../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/team_worktree_isolation_agenttool_cn.md
---

# Team 成员执行环境与交付

## 1. 设计定位与阅读说明

本文维护 agent-core 普通 Team 成员的执行环境和交付。成员装配决定执行路径、项目根和私有工作区；成员登记与启动传递 worktree 和工具权限约束；宿主可提供共享交付目录。当前契约见 [Team Workspace S](../../../specs/agent_teams/S_13_team-workspace.md)、[Team Tools Contract S](../../../specs/agent_teams/S_08_team-tools-contract.md)和[团队共享产物 S](../../../specs/agent_teams/S_26_team-shared-deliverables.md)。实施经过与验证证据保存在四份 F。

## 2. 背景、目标与范围

早期装配复用一个工作目录来承载命令执行、成员数据和共享产物。切换到 worktree 或缺少项目目录时，成员私有数据、临时文件与最终产物容易跟随同一个路径变化。目标是让调用者分别配置执行目录和项目根，保留成员私有数据位置，并将宿主提供的共享交付路径传给成员与文件工具。

本设计覆盖本仓原生成员路径装配、外部 CLI 的路径和上下文入口、原生成员 worktree、团队工具权限与审批，以及共享产物路径注入、文件工具版本控制和更新通知。宿主负责分配会话产物根和成员临时目录。目录绑定、演进模板与会话正文外置由[可演进 Team 工作区 D](../D_20260812_evolvable-team-workspace/design.md)维护。

## 3. 设计约束、假设与待决问题

- [Agent Teams 架构](../../../architecture/agent-teams/architecture.md)定义共享工作区职责。成员路径优先级和共享目录注入以现行 S 为准。
- 宿主如提供共享目录，传入可访问的绝对路径，并维持同一团队会话的共享产物根。成员工作路径从按成员派生的上下文解析。
- 本仓的路径判定以工具收到的路径为输入。真实网络工作区和跨进程宿主分配由实际接入验证。

## 4. 总体方案与设计取舍

```mermaid
flowchart LR
    A["成员登记与启动"] --> C["成员装配"]
    A --> G["工具权限与 Leader 审批"]
    A --> H["worktree 创建与复用"]
    H --> C
    B["宿主 BuildContext"] --> C
    C --> D["执行目录、项目根与私有 workspace"]
    B --> E["团队上下文与共享 outputs"]
    E --> F["TeamWorkspaceRail 文件工具处理"]
```

- **分别传递三种成员路径。** 执行路径改变时，成员私有 workspace 仍由成员装配维护，项目标识沿用显式配置。保留旧配置只填 `cwd` 的用法。
- **以共享 outputs 绝对路径交付。** 团队上下文给出同一会话的交付入口，成员临时文件保存在各自的执行目录。早期以 `.team/` 相对路径写产物的方式依赖 cwd 与链接位置一致，容易形成多个落盘位置。现有显式挂载继续支持目录浏览。
- **由宿主分配，本仓消费。** 将工作目录解析和共享路径作为可选宿主输入，使基础 `BuildContext` 也能装配成员，宿主无需通过变更私有 workspace 来注入这两项能力。

- **按工具请求独立判定权限。** 成员级覆盖只可收紧。路径或工作副本的选择不改变权限判定，权限链路和路径链路各有验证条件。

## 5. 详细设计

### 5.1 原生成员路径解析

| 路径 | 当前装配与消费 |
| --- | --- |
| `cwd` | worktree 优先，其次为 `agent_spec.project_root or agent_spec.cwd`，再尝试 `BuildContext.derive(member_name=…).resolve_member_work_dir()`。基础上下文返回 `None`，随后普通 DeepAgent 初始化用成员 workspace 根兜底。 |
| `workspace` | 成员装配产生的私有目录，用于成员数据和资源。切换 worktree 只影响执行位置，成员目录继续沿既有绑定与清理流程管理。 |
| `project_root` | 优先保留装配时的显式项目路径。有 worktree 时仍以该项目路径为项目根。普通 DeepAgent 初始化时如缺少配置，缺省值跟随实际 cwd。 |

普通 DeepAgent 在对应 asyncio 任务内初始化路径上下文。相对路径按 cwd 解析。本地文件和 shell 在未显式指定可用根时，按各自操作规则读取 workspace、project_root 与 cwd 作为默认路径范围。 [成员装配](../../../../../openjiuwen/agent_teams/agent/agent_configurator.py) · [DeepAgent 初始化](../../../../../openjiuwen/harness/deep_agent.py) · [文件操作](../../../../../openjiuwen/core/sys_operation/local/fs_operation.py) · [Shell 操作](../../../../../openjiuwen/core/sys_operation/local/shell_operation.py)

外部 CLI 的 cwd 依次取显式 CLI 配置、worktree、宿主项目路径和团队共享工作区。Claude 路径装配可将去重后的其余候选作为额外目录。该路径由外部 CLI 启动入口管理。 [外部 CLI 路径](../../../../../openjiuwen/agent_teams/spawn/external_cli_spawn.py)

### 5.2 原生成员 worktree

原生成员登记可传 `isolation="worktree"`。登记校验要求活动团队 session、宿主显式项目目录以及可识别的 Git 仓库。启动时，运行上下文或 seed 的 `disable_teammate_worktree` 可跳过创建。其余情况按团队和成员定位元数据，并核对 session、项目指纹及托管根后复用工作副本。匹配但路径丢失时先清理旧路径元数据，再创建并写入新的关联。worktree 供执行目录使用，成员私有 workspace 仍沿原路径。 [成员登记](../../../../../openjiuwen/agent_teams/tools/team.py) · [所有者范围](../../../../../openjiuwen/agent_teams/worktree/session_scope.py) · [复用判定](../../../../../openjiuwen/agent_teams/worktree/member_state.py)

正常收尾只处理当前会话归属的副本。团队运行时生成的文件可在脏状态中排除；有用户改动、贡献提交、hook 管理或无法核实的副本保留。显式清理还扫描失去成员元数据的当前会话工作树。内联调度成员复用 worktree 入口，其开关和退场规则见[任务图调度 D](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md)。 [worktree 生命周期](../../../../../openjiuwen/agent_teams/worktree/lifecycle.py)

### 5.3 成员权限与 Leader 审批

`TeamPermissionRail` 复用权限引擎的 ALLOW、DENY、ASK 判定。启用团队权限时，Core 跳过旧的按工具名挂载 `TeamToolApprovalRail`，完整权限 Rail 由宿主装配。成员级覆盖通过 `narrow_permissions` 收紧。ASK 请求成功通知 Leader 后，`TeamApprovalOrchestrator` 返回中断指示；通知未取得消息 ID 时，返回 `None`，不产生这条 Leader 中断交接。Leader 的会话内批准不写入成员本地的全局许可。 [成员装配](../../../../../openjiuwen/agent_teams/agent/agent_configurator.py) · [权限 Rail](../../../../../openjiuwen/agent_teams/rails/team_permission_rail.py) · [收紧规则](../../../../../openjiuwen/agent_teams/security/narrowing.py)

`approve_tool` 先尝试写定向 JSON 消息，再尝试发布 `TOOL_APPROVAL_RESULT`。事件按成员和原 `tool_call_id` 构造恢复输入，邮箱轮询可在中断期间消费已落库的审批消息；恢复入口过滤过期或不匹配的输入。事件发布失败时，只有已落库的消息才能提供邮箱回退。当前 `approve_tool` 未检查写入返回的消息 ID，因此返回成功仅表示处理了审批请求，不能确认消息已经持久化或成员已经恢复。 [审批入口](../../../../../openjiuwen/agent_teams/tools/team.py) · [消息写入](../../../../../openjiuwen/agent_teams/tools/message_manager.py) · [事件消费](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/agent_lifecycle.py) · [邮箱消费](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/message.py) · [恢复入口](../../../../../openjiuwen/agent_teams/agent/team_agent.py)

### 5.4 共享产物注入与写入

`BuildContext.team_outputs_dir` 缺省为 `None`。宿主为无项目团队分配目录后，原生路径经 TeamPolicyRail 和 TeamContextTracker 将 outputs 投影到团队信息，外部 CLI 的上下文构建同样读取该字段。已有项目或宿主无法分配目录时，沿用项目工作路径或成员路径回退。基础上下文自身不创建会话产物根。 [BuildContext](../../../../../openjiuwen/harness/schema/build_context.py) · [团队上下文](../../../../../openjiuwen/agent_teams/team_context.py)

有 workspace manager 的团队可装配 `TeamWorkspaceRail`。Rail 从对象或 JSON 参数读取 `file_path`，以绝对路径和 `commonpath` 判断是否命中配置的 outputs。该判断预期调用方传绝对路径，未配置 outputs 时跳过。命中后，`read_file`、`glob`、`grep`、`list_files` 及 `write_file`、`edit_file` 可触发分布式拉取，写工具在 LOCK 策略下还检查现有锁。当前冲突分支记录日志和 `workspace_lock_rejected` 标记，Rail 本身没有中止工具调用。

命中的写工具进入收尾回调时，Rail 将路径转换为共享工作区相对路径。启用版本控制时尝试 `auto_commit`，配置事件回调时发布 `WORKSPACE_ARTIFACT_UPDATED`。回调不以工具成功或取得 commit SHA 为前提，更新事件不能单独证明写入、提交或推送成功。 [产物 Rail](../../../../../openjiuwen/agent_teams/team_workspace/rails.py) · [工作区管理](../../../../../openjiuwen/agent_teams/team_workspace/manager.py)

## 6. 影响面与实施设计

| 实施单元 | 责任与验证入口 |
| --- | --- |
| 成员路径拆分 | 装配和路径上下文消费一致。检查项目路径、worktree 和基础上下文回退，对应 F_69。 |
| worktree 隔离 | 登记隔离选项并校验宿主能力，管理副本的启动、复用和收尾，对应 worktree F_38。 |
| 成员权限与审批 | 保存收紧规则，经权限引擎和 Leader 审批回到原工具调用，对应权限 F_38。 |
| 共享交付路径 | 同一会话成员获得共享 outputs，各自临时 cwd 由宿主或默认分支确定。检查文件工具命中范围与更新回调，对应 F_89。 |

相关 S 继续维护现行接口与配置契约。F_69 和 F_89 记载的宿主路径布局作为历史背景，本文只登记本仓负责的行为。

## 7. 兼容与迁移

只配置旧 `cwd` 的成员仍可将该路径用作显式项目入口。`.team/{team_name}` 与 worktree 内的 `.team` 可按需显式挂载。常规装配及共享产物提示使用独立 outputs 路径，文件工具是否触发共享策略由 outputs 路径判定。

## 8. 验证设计与通过条件

| 场景 | 通过条件 |
| --- | --- |
| 有项目，无 worktree | cwd 指向项目，project_root 保留项目标识，workspace 仍指向成员私有目录。 |
| 有项目，启用 worktree | cwd 指向 worktree，project_root 仍指项目，workspace 不随 worktree 迁移。 |
| 无项目，宿主提供成员 work 与共享 outputs | 不同成员获得不同 cwd，同一会话上下文显示同一个 outputs。使用文件工具写入命中目录时，按配置触发提交和通知；同卷下目录外写入不触发共享策略。 |
| 宿主未分配路径 | 基础上下文返回 `None`，普通 DeepAgent 以 workspace 初始化 cwd，团队上下文省略 outputs，Rail 不拦截共享产物。 |
| worktree 复用与收尾 | 核对团队、会话和成员范围内的副本复用。正常收尾清理确认无贡献的副本，有改动、有贡献或无法确认的副本仍保留；显式团队清理验证独立的移除路径。 |
| 工具权限与 Leader 审批 | 成员覆盖只可收紧。需要审批时核对中断保留、审批消息持久化、调用标识匹配和恢复。Leader 会话内许可不写入成员的全局许可。 |

既有检查入口为[成员装配测试](../../../../../tests/unit_tests/agent_teams/agent/test_agent_configurator.py)和[共享产物拦截测试](../../../../../tests/unit_tests/agent_teams/team_workspace/test_outputs_interception.py)。其他既有入口为[权限收紧用例](../../../../../tests/unit_tests/agent_teams/test_permission_narrowing.py)、[worktree 用例](../../../../../tests/unit_tests/agent_teams/test_spawn_manager_worktree.py)及[目录隔离用例](../../../../../tests/unit_tests/agent_teams/agent/test_worktree_context_isolation.py)。上表为通过条件，原执行结果见 F。

## 9. 设计风险与已知限制

目录匹配是当前文件工具链路中的路径判定。系统级沙箱、符号链接安全与外部 CLI 的文件权限由各自执行层提供。产物路径缺省时，成员按既有目录处理交付文件。

## 10. 按日期记录的评审与设计修订

本文依据当前代码补录。历史审批和验收日期无可核实记录。

2026-11-13，按本会话确认合并两份设计的维护入口，并保留原有验证范围。

## 11. 参考与交接

- jiuwenswarm 的权限策略及 ASK 对宿主的约束见[Team 成员权限 D](../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/team_permission_design.md)。
- jiuwenswarm 的Worktree 选择和隔离的宿主语义见[Team Worktree 隔离 D](../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/team_worktree_isolation_agenttool_cn.md)。


- 直接实施 [Team F_69 成员路径拆分](../../../features/agent_teams/F_69_cwd-workspace-project-root-separation.md)，本仓范围为配置、成员装配、DeepAgent 路径上下文和本地操作。
- 直接实施 [Team F_89 共享 outputs](../../../features/agent_teams/F_89_team-shared-deliverables-outputs.md)，本仓范围为宿主路径消费、团队上下文和共享产物 Rail。
- [可演进 Team 工作区 D](../D_20260812_evolvable-team-workspace/design.md)维护目录绑定与演进。同一成员的执行目录及共享产物路由见本文。

- 直接实施 [成员权限系统 F_38](../../../features/agent_teams/F_38_team-permission-system.md)。
- 直接实施 [成员 worktree 隔离 F_38](../../../features/agent_teams/F_38_team-teammate-worktree-isolation-agenttool.md)。
- [调度内联成员隔离 F 的「决策」](../../../feature-impl/F_20261022_2319_inline-member-worktree-isolation.md#决策)说明调度工具如何复用成员隔离入口。
- [Team 成员权限与执行隔离](../D_20261111_1704_member-execution-boundaries/design.md)保留合并前设计和稳定标识。

<a id="related-bugfix-records"></a>
## 相关修复记录

以下 B 仅关联各条列明的现有机制修复，独立于直接实施 F 清单；不改变 F/P 归属、设计生命周期或历史审批与验证结论。

- [单分支仓库的 worktree 基线失效导致调查成员未启动](../../../bugfix/agent_teams/B_08_single-branch-worktree-startup-failure.md)（B_20261107_1702_agent-teams-single-branch-worktree-startup-failure）：原生成员隔离 worktree 的 Git 基线解析与本地、远程节点边界。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../specs/S_20260901_team-workspace.md#原生成员的路径边界`
- `../../../bugfix/B_20261026_single-branch-worktree-startup-failure.md#bugfix-design-association`


### 可读的旧格式关联原稿

这些原稿保持原文件形态，以直接链接定位。

- [jiuwenswarm/team_permission_design](../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/team_permission_design.md)
- [jiuwenswarm/team_worktree_isolation_agenttool_cn](../../../../../../jiuwenswarm/.agents/agent-docs/designs/archive/team_worktree_isolation_agenttool_cn.md)
