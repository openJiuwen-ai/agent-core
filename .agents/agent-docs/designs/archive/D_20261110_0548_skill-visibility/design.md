---
id: D-20261110-0548-skill-visibility
type: D
title: Team Skill 单库与可见性
slug: skill-visibility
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
tags:
- skills
- visibility
- workspace
scope: Team 共享 Skill 库、声明写入权威及运行时可见性
related:
- D-20261110-0548-review-feedback-evolution
- SDD-0011
- D-20261109-1431-protocol-and-providers
files: []
path_topic: skill-visibility
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team Skill 单库与可见性

## 1. 设计定位与阅读说明

原生 Team 成员和普通 SwarmFlow worker 从同一物理库读取 Skill。团队和成员用声明文件维护可见性，可以调整可见范围而无需复制 Skill 内容。本文根据当前代码和历史 F 补记已经实现的设计边界，实施经过和历史验证见第 11 节。

## 2. 背景、目标与范围

同一份 Skill 过去可能同时存在于库、团队视图和成员目录。副本会随安装、撤销和重启产生偏差。单库方案将 Skill 实体、库级启停和团队授权分开管理。Team 工作区维护目录和声明文件的播种，Skill 层维护可见性。宿主可配置库的位置。

范围覆盖团队与成员声明的生成、写入、合成，以及原生成员和普通 worker 的消费。专家模板的包内能力、独立 DeepAgent 的 Skill 发现和外部 CLI 的 Portable Skills 各自有维护入口。jiuwenswarm 的授权 RPC 与旧视图迁移只作历史背景。

## 3. 设计约束、假设与待决问题

- [Agent Teams 概览](../../../architecture/agent-teams/overview.md)与[架构](../../../architecture/agent-teams/architecture.md)规定 Team 侧的装配职责。
- [Team Workspace S](../../../specs/agent_teams/S_13_team-workspace.md)维护共享工作区、播种和挂载。库级启停沿用 [Skill Library State S](../../../specs/harness/S_07_skill-library-state.md)。
- 可见性约束 Skill Rail 的发现和调用视图。底层文件访问仍由工作区、系统操作及权限配置约束。

## 4. 总体方案与设计取舍

```mermaid
flowchart LR
    Manager[Team 工作区管理器] --> Team[团队声明]
    Builder[成员 Skill Rail 工厂] --> Member[成员声明]
    Team --> Provider[可见性 Provider]
    Member --> Provider
    State[库级禁用清单] --> Provider
    Provider --> Rail[TeamSkillUseRail]
    Library[共享 Skill 库] --> Rail
    Rail --> View[提示词视图与 Skill 工具]
```

箭头表示声明产生、读取与结果流向。

| 取舍 | 依据与代价 |
| --- | --- |
| 单库存实体，声明表达可见性 | 安装、更新和读取共享同一来源。相应地，库里实体更新会影响能看见该 Skill 的成员。每个团队或成员维护一份独立副本的方案会引入漂移，排除理由见 F_79。 |
| 用声明合成开放范围和禁止范围 | allow 并集允许成员拥有团队默认范围之外的显式授权。团队 deny 和库级禁用仍能撤回某个 Skill。空 allow 允许后续安装的 Skill 自然进入候选。 |
| 保留 Team 专用 Rail | 复用通用 Skill Rail 的装载能力，集中处理 Team 声明、刷新和撤权。Team 侧承担装配与配置，独立 Agent 保持原有使用方式。 |

## 5. 详细设计

### 5.1 实体、声明与写入权威

| 数据 | 位置及写入方 | 读侧作用 |
| --- | --- | --- |
| Skill 实体 | `paths.global_skills_dir()`，由安装与内置 Skill 播种写入。宿主可改指库根 | Rail 从库根发现包 |
| 库级开关 | 库根 `skills_state.json`，由安装和启停管理写入 | 向所有读取该库的 Team Rail 提供禁用名单 |
| 团队声明 | 共享工作区根 `skills-visibility.json`，由 `TeamWorkspaceManager` 唯一负责默认播种 | 空 allow 初始继承全库，已有声明保持原样 |
| 成员声明 | 成员 workspace 根的同名文件，由 `create_team_skill_use_rail()` 负责默认播种 | 蓝图 `skills` 只提供首写 allow；已有声明继续生效 |

声明写入使用跨进程文件锁和原子替换。默认播种、迁移、显式授权的等级依次是 0、10、100。播种只在新等级严格高于已有等级时替换 allow，并保留既有 deny。显式 `set_skill_visibility()` 替换两组名单，`update_skill_visibility()` 在同一锁内读、改、写。两者都标记显式授权，后续默认播种或迁移不会覆盖。声明读取无锁，通过原子替换读取完整旧值或完整新值。旧声明的 `authority` 缺失或类型无效时，有 `bootstrapped_from` 按默认播种处理，无该标记按显式授权处理，避免历史授权被新的默认值覆盖。[路径](../../../../../openjiuwen/agent_teams/paths.py) · [团队播种](../../../../../openjiuwen/agent_teams/team_workspace/manager.py) · [声明读写](../../../../../openjiuwen/agent_teams/skill/visibility.py)

### 5.2 合成、刷新与撤权

`compose_skill_visibility()` 取团队和成员 allow 的并集，将两层 deny 与库级禁用合并。合成后的 allow 非空时，Skill 必须命中 allow。合成结果为空时，全部候选仍要经过 deny 和库级禁用过滤。仅从一层 allow 移除某个名称，另一层仍可能允许它。删除最后一项 allow 会恢复无白名单过滤。要明确撤销访问，使用相应范围的 deny 或库级禁用。团队声明路径未配置时，文件 Provider 可只读取成员声明和库级禁用。

声明文件缺失、不可读或损坏时，读侧为该层返回空声明，其他可用层仍参与合成。若整个可见性 Provider 调用抛错，Rail 保留上一次生效的 allow 和 deny。Rail 在 `before_invoke` 刷新 Skill，在模型调用前比较包含合成名单的快照签名。`skill` 和启用时的 `list_skill` 通过 `get_skills_for_session()` 合并会话基线与当前发现结果，再按最近一次生效的名单过滤。完成刷新后，被撤销的 Skill 即使仍在基线中也无法通过这些工具解析。提示词保留会话基线，运行时附件报告可见性变化。[合成与文件 Provider](../../../../../openjiuwen/agent_teams/skill/visibility.py) · [Rail 刷新及调用视图](../../../../../openjiuwen/agent_teams/rails/team_skill_use_rail.py)

### 5.3 原生成员与普通 worker 装配

原生成员装配和普通 SwarmFlow worker 使用同一 RailSpec 构造逻辑。装配保留蓝图显式声明的 Skill Rail，并为已有 `core.team.skill_use` 声明补齐缺少的身份和路径。没有现成 Skill Rail 且成员身份可用时，装配默认的 `core.team.skill_use`。原始配置中的 Skill 名作为成员播种输入，装配后的 Spec 清空通用 `skills` 并关闭通用自动发现。已有系统操作 Rail 时，默认关闭 Team Skill Rail 的 `read_file` 和 `bash` 兜底。显式设置的 `include_tools` 继续生效，工具注册会跳过已有同名能力。provider 在成员名或成员声明路径缺失时跳过装配。

原生成员优先使用已经解析的成员 workspace 根目录。普通 worker 按已分配的成员名查标准成员声明路径，即使隔离模式把 `cwd` 指到 worktree，声明仍在 worker workspace。两条路径都优先使用已知的共享工作区根目录，缺失时走标准团队路径。蓝图显式提供的非空路径优先。[RailSpec 装配](../../../../../openjiuwen/agent_teams/skill/rail_spec.py) · [Provider 构建](../../../../../openjiuwen/agent_teams/rails/elements.py) · [原生成员配置](../../../../../openjiuwen/agent_teams/agent/agent_configurator.py) · [SwarmFlow worker 配置](../../../../../openjiuwen/agent_teams/workflow/backends/team_worker_backend.py)

## 6. 影响面与实施设计

| 实施单元 | 责任及依赖 | 验证 |
| --- | --- | --- |
| 声明与共享库定位 | 工作区播种、可见性读写、库级启停与宿主路径配置 | V-01、V-02 |
| Team Skill 消费 | RailSpec 装配、可见性合成、刷新与已撤销 Skill 的调用限制 | V-02、V-03 |

## 7. 兼容与迁移

Team 工作区仍可为共享产物建立挂载。安装和内置 Skill 播种仍向共享库写入。F_79 的 D8、D9 记录了 jiuwenswarm 宿主的授权 RPC 和旧目录迁移，此处仅引用其历史边界。外部 CLI 的项目内复制由 [Harness 协议与 Provider 扩展 D](../D_20261109_1431_harness-protocol-and-providers/design.md#可移植技能portable-skills) 维护。[历史 RPC](../../../features/agent_teams/F_79_team-scoped-skill-library-and-visibility.md#d8rpc-授权面jiuwenswarm) · [历史迁移](../../../features/agent_teams/F_79_team-scoped-skill-library-and-visibility.md#d9存量迁移)

## 8. 验证设计与通过条件

| 编号 | 场景与通过条件 | 验证入口 |
| --- | --- | --- |
| V-01 | 用默认播种、迁移、显式授权的不同写入顺序验证优先级。较低等级不覆盖较高等级，升档播种保留 deny，并发更新不会产生半写文件。 | [声明用例](../../../../../tests/unit_tests/agent_teams/test_skill_visibility.py) · [写锁用例](../../../../../tests/unit_tests/agent_teams/test_skill_file_lock.py) |
| V-02 | 对同一 Skill 设置团队与成员 allow、deny 和库级禁用，再改变声明。验证 allow 并集、删除最后一项 allow、deny 优先、声明读失败与 Provider 异常的不同回退，以及刷新后会话工具对已撤销 Skill 的过滤。 | [声明用例](../../../../../tests/unit_tests/agent_teams/test_skill_visibility.py) · [Rail 用例](../../../../../tests/unit_tests/agent_teams/test_team_skill_use_rail.py) |
| V-03 | 用同一库装配原生成员与普通 worker。核对声明路径、已有 Rail 的参数保留、系统操作工具兜底，以及通用自动发现关闭。 | [装配用例](../../../../../tests/unit_tests/agent_teams/test_team_skill_assembly.py) · [路径用例](../../../../../tests/unit_tests/agent_teams/test_skill_visibility_paths.py) |

## 9. 设计风险与已知限制

单层声明损坏会移除该层原有约束，应区分声明读取警告与 Rail Provider 调用失败。文件锁保证声明更新的原子性，其范围限于单份声明文件。库级禁用和 Skill 实体由各自的维护入口管理。

## 10. 按日期记录的评审与设计修订

2026-11-10 按本会话确认的补建范围整理草案。历史实施与验证记录见 F_79。

2026-11-10 本会话用户确认正文，按当前代码已实现的范围归档。

## 11. 参考与交接

- 直接实施和历史验证见 [F_79 Team Skill 单库与可见性（F_20261107_1732_agent-teams-team-scoped-skill-library-and-visibility）](../../../features/agent_teams/F_79_team-scoped-skill-library-and-visibility.md)。
- 审核反馈在团队终态使用挂载的团队演进 Rail，职责见 [Team 审核反馈与 Skill 演进](../D_20261110_0548_review-feedback-evolution/design.md)。工作区内提示词、工具描述及缓存的演进由 [可演进 Team 工作区](../D_20260812_evolvable-team-workspace/design.md) 维护。
- 后续调整声明来源、写入优先级、合成规则或装配条件时，以第 8 节验证受影响的边界，实施与验证结果记录在相应 F。
