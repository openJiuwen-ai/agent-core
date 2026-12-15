---
title: 设计文档迁移与跨仓引用
author: null
author_note: 历史作者待确认；缺少原 owner 和可靠创建署名
id: migration-20261026
type: reference
modules: []
files: []
source_repository: agent-core
source_commit: c901180d2cccfd3d5509e11a3ada723d413fd84a
source_path: .agents/agent-docs/designs/migration-20261026.md
source_blob: 06a1032133c3bd0114f99b63295db6e162733a1d
source_sha256: 5edc1a41159224cf42393419ff900cb2a4ae6bfaf8aa034a33be1f3051db6e22
---

# 设计文档迁移与跨仓引用

> 本文承接原迁移说明，以下背景、表格和验证陈述属于 2026-10-26 批次，不代表当前目录、文档数量或最新验证结果。原作者与历史标识保留；仅调整资料类型、归档说明及必要链接表达。
>
> 本仓角色：设计迁出方；保留 Core 通用技能、底层设计和既有契约。原记录未列出 Core 独立执行的逐项验证证据，缺失信息保持未知，不引用 Swarm 结果补成本仓通过。
>
> [本仓迁移导航](../../DOCUMENT_HISTORY_INDEX.md) · [当前设计入口](../../designs/README.md) · [固定 Git 原文](https://gitcode.com/openJiuwen/agent-core/blob/c901180d2cccfd3d5509e11a3ada723d413fd84a/.agents/agent-docs/designs/migration-20261026.md)。来源提交、原路径、Git blob 和原文 SHA-256 见 frontmatter；原始链接表达可从该版本恢复。

2026-10-26：JiuwenSwarm 应用及应用接入设计从 agent-core 迁至 JiuwenSwarm 仓库；core 保留通用技能和底层设计。
设计正文、历史编号、审批与日期保持原样，附件随文档迁移。路径变化不表示方案已实现或重新通过评审。
本次没有迁移 core 的 specs、features、bugfix，跨仓设计仍引用各自的真实实现与契约。

| 设计 | 当前维护位置 | 归属依据 |
|---|---|---|
| SDD-0009-jiuwen-tui-swarmflow-human-session-adaptation | [文档](https://gitcode.com/openJiuwen/jiuwenswarm/blob/192ee9b1df45f85e4481802f9699ce64ccd2ebde/.agents/agent-docs/designs/archive/SDD-0009-jiuwen-tui-swarmflow-human-session-adaptation/design.md) | JiuwenSwarm TUI 接入与交互 |
| SDD-0010-jiuwen-tui-nested-workflow-and-budget-observability | [文档](https://gitcode.com/openJiuwen/jiuwenswarm/blob/192ee9b1df45f85e4481802f9699ce64ccd2ebde/.agents/agent-docs/designs/archive/SDD-0010-jiuwen-tui-nested-workflow-and-budget-observability/design.md) | TUI 嵌套工作流与预算展示 |
| SDD-0028-swarmflow-verify-fork-observability | [文档](https://gitcode.com/openJiuwen/jiuwenswarm/blob/192ee9b1df45f85e4481802f9699ce64ccd2ebde/.agents/agent-docs/designs/archive/SDD-0028-swarmflow-verify-fork-observability/design.md) | core 事件与 JiuwenSwarm 前端联合设计，随应用呈现侧维护 |
| SDD-0025-trajectory-session-store-and-serving | [文档](https://gitcode.com/openJiuwen/jiuwenswarm/blob/192ee9b1df45f85e4481802f9699ce64ccd2ebde/.agents/agent-docs/designs/proposals/SDD-0025-trajectory-session-store-and-serving/design.md) | JiuwenSwarm 轨迹存储与读取 API |
| SDD-0026-trajectory-observability-web-ui | [文档](https://gitcode.com/openJiuwen/jiuwenswarm/blob/192ee9b1df45f85e4481802f9699ce64ccd2ebde/.agents/agent-docs/designs/proposals/SDD-0026-trajectory-observability-web-ui/design.md) | JiuwenSwarm Web 轨迹 UI |
| SDD-0029-team-session-runtime-integration | [文档](https://gitcode.com/openJiuwen/jiuwenswarm/blob/192ee9b1df45f85e4481802f9699ce64ccd2ebde/.agents/agent-docs/designs/proposals/SDD-0029-team-session-runtime-integration/design.md) | JiuwenSwarm AgentRuntime / TeamManager 生命周期接入 |
| team_expert_group_manifest_design.md | [文档](https://gitcode.com/openJiuwen/jiuwenswarm/blob/192ee9b1df45f85e4481802f9699ce64ccd2ebde/.agents/agent-docs/designs/archive/team_expert_group_manifest_design.md) | JiuwenSwarm Team 模式配置、装配或应用接入设计 |
| team_permission_design.md | [文档](https://gitcode.com/openJiuwen/jiuwenswarm/blob/192ee9b1df45f85e4481802f9699ce64ccd2ebde/.agents/agent-docs/designs/archive/team_permission_design.md) | JiuwenSwarm Team 模式配置、装配或应用接入设计 |
| team_plan_design.md | [文档](https://gitcode.com/openJiuwen/jiuwenswarm/blob/192ee9b1df45f85e4481802f9699ce64ccd2ebde/.agents/agent-docs/designs/archive/team_plan_design.md) | JiuwenSwarm Team 模式配置、装配或应用接入设计 |
| team_worktree_isolation_agenttool_cn.md | [文档](https://gitcode.com/openJiuwen/jiuwenswarm/blob/192ee9b1df45f85e4481802f9699ce64ccd2ebde/.agents/agent-docs/designs/archive/team_worktree_isolation_agenttool_cn.md) | JiuwenSwarm Team 模式配置、装配或应用接入设计 |

另一仓库设计见 [设计索引](https://gitcode.com/openJiuwen/jiuwenswarm/blob/192ee9b1df45f85e4481802f9699ce64ccd2ebde/.agents/agent-docs/designs/INDEX.md)。跨仓相对链接按当前两个仓库同级放置；其他目录布局按稳定设计标识到相应仓库索引定位。
SDD-0009、SDD-0010、SDD-0028 中的历史 `agent_teams/workflow` 模块名属于 core；迁移不批量改写历史元信息。
SDD-0029 的历史 `modules: [agent_teams]` 与正文所有权不同，应用运行时归属以正文与源码为准。
SDD-0019 的 allocator/模型组协议、SDD-0022/0023/0024 的 core 观测框架、导出与投影，以及群聊 core 协议仍由 core 维护。
