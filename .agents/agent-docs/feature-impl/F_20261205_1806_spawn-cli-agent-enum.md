---
title: spawn_teammate 与内联成员的 cli_agent 枚举
slug: spawn-cli-agent-enum
type: F
status: implemented
author: zhanglongmin
author_email: zhanglongmin@huawei.com
created: 2026-12-05
updated: 2026-12-05
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/tools/tool_member.py
- openjiuwen/agent_teams/tools/tool_task.py
designs: []
design_note: 设计在本特性对话内定稿（enum vs 动态描述行 vs STRINGS 插值的取舍见拒绝方案），动机源于 F_20261125_1927 的插件供给场景，无独立设计文档。
id: F_20261205_1806_spawn-cli-agent-enum
path_date: '2026-12-05'
path_topic: spawn-cli-agent-enum
path_date_note: 原稿 .agents/agent-docs/features/F_20261205_1806_spawn-cli-agent-enum.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '18:06'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261205_1806_spawn-cli-agent-enum.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: adf30dd5e161c66e60604a7a72458dd83e0ae183
  migration_sha256: 48484875fd58b8493bb45199669f65fb80706da968e627891c2d2181004d25b4
- migration_source: .agents/agent-docs/features/F_20261205_1806_spawn-cli-agent-enum.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: adf30dd5e161c66e60604a7a72458dd83e0ae183
  migration_sha256: 48484875fd58b8493bb45199669f65fb80706da968e627891c2d2181004d25b4
migration_source: .agents/agent-docs/features/F_20261205_1806_spawn-cli-agent-enum.md
migration_revision: 719e49cdb05c2bfa988c4ddcae158da2125cd54d
migration_blob: adf30dd5e161c66e60604a7a72458dd83e0ae183
migration_sha256: 48484875fd58b8493bb45199669f65fb80706da968e627891c2d2181004d25b4
---

# spawn_teammate 与内联成员的 cli_agent 枚举（F_20261205_1806）

- 日期：2026-12-05
- 设计：无独立 D——设计在本特性对话内定稿（见 design_note）
- design_note：动机源于 [F_20261125_1927](F_20261125_1927_team-reliability-harness-events_team-create-harness-event.md)
  的插件供给场景——队长需要在调用前知道当前团队声明的 Agent 类型（含插件供给的
  `acme.my_agent`）。方案取舍（enum vs 动态描述行 vs STRINGS 插值）在对话内
  完成并记入拒绝方案，无独立设计文档。

## 背景

`spawn_teammate` 的 `cli_agent` 参数此前是纯 `string`——参数描述告诉模型
"填写 spec.external_cli_agents 中预先声明的类型"，但没告诉它**是哪些**。队长
只能靠猜或试错，对插件供给的新类型尤其如此（模型不可能凭训练数据知道
`acme.my_agent` 的存在）。

## 落地内容

- **`spawn_teammate` 的 `cli_agent` 加 `enum`**（`tool_member.py`）：
  构造期从 `team.external_cli_kinds()`（即 spec 的 `external_cli_agents`
  声明集）动态生成——**每团队构造一次、每次从当前 spec 读**，不是硬编码。
  A 团队声明了 `claude / acme.my_agent`，它的 enum 就是这两个；B 团队没声明
  插件类型，它的 enum 里就没有。
- **scheduled `create_task` 的内联 `member.cli_agent` 同步加 `enum`**
  （`tool_task.py`）：同一信号、两个表面——队长经两条路径（`spawn_teammate`
  顶层 / `create_task` 内联 `member` 对象）都能看到声明集。
- 参数描述文案**不动**（i18n 约定：参数描述是字面量，动态内容走 schema /
  md 槽——enum 把动态值集放进 schema 层，比描述文字更强：约束而非提示）。

## 拒绝的方案

- **参数描述动态插值列出声明类型**——违反 i18n 约定"参数描述（STRINGS）一律
  字面量，随场景变化的文案走 md 槽或新 desc_key"；且描述文字是提示、enum 是
  约束，后者信息量严格更强。
- **md 槽动态行（`builtin_model_param_rows` 模式）追加"本团队声明的类型：…"**——
  可行但作为 enum 的补充价值有限：enum 已在 schema 层给出值集，重复一遍浪费
  token；不采纳。

## 关键事实

- **enum 的"动态"维度**：值的来源是构造期从本团队 spec 生成（跨团队动态），
  固定只发生在构造后——而 spec 本身在团队生命周期内静态（能力上限哲学），
  enum 与数据源生命周期同拍，不存在"enum 过期"的时刻。
- **先例**：`ReportToLeaderTool` 的 `to: enum`（F_57 双层执法——schema 约束
  管宿主 LLM，invoke 白名单管 MCP 客户端）；`builtin_model_param_rows` 槽
  （F_113——构造期从 spec 声明的目录动态生成参数面）。
- **插件卸载后**：spec 不变、enum 不变，spawn 落到创建期明确失败（F_20261125_1927
  的既定生命周期语义，见其"卸载与存量成员"条）。

## 验证基线

- `tests/unit_tests/agent_teams/tools/test_tool_expert.py` 新增
  `test_cli_agent_enum_lists_the_declared_kinds`：声明 `claude +
  acme.my_agent` 两类后，`spawn_teammate` 与内联 `member` 的 `cli_agent.enum`
  均恰为 `["acme.my_agent", "claude"]`（排序）；门关时参数不存在（既有用例
  `test_inline_member_offers_cli_fields_only_when_cli_kinds_are_declared`
  已覆盖）。
- `tests/unit_tests/agent_teams/tools/` 全量：454 passed。

## 已知遗留

- 无。
