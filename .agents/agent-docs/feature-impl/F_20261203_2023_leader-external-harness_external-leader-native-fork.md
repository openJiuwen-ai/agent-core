---
id: F_20261203_2023_external-leader-native-fork
title: 外部 Leader 下从原生队友 fork
type: F
author: alan_cheng
modules: [agent_teams]
files:
  - openjiuwen/agent_teams/schema/blueprint.py
  - openjiuwen/agent_teams/tools/team.py
  - openjiuwen/agent_teams/tools/tool_member.py
  - openjiuwen/agent_teams/tools/tool_expert.py
  - openjiuwen/agent_teams/spawn/external_leader.py
  - openjiuwen/agent_teams/agent/agent_configurator.py
  - openjiuwen/agent_teams/tools/locales/
designs: [D-20261110-1839-leader-external-harness]
design_note: 放开 D-20261110-1839 D-02 中"外部 Leader 不带 fork"的限制，只保留以 Leader 自身为来源这一项不支持。
path_date: '2026-12-03'
path_topic: leader-external-harness_external-leader-native-fork
path_date_note: 原稿 .agents/agent-docs/features/F_20261203_2023_external-leader-native-fork.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '20:23'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261203_2023_external-leader-native-fork.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 0aa5f7c6a5ece7a15630ea249fc8b288c9755846
  migration_sha256: d633f7fe10b333465790bbe7fd61ed5c1aa7af470457cdebd9f1c03935932d0c
- migration_source: .agents/agent-docs/features/F_20261203_2023_external-leader-native-fork.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 0aa5f7c6a5ece7a15630ea249fc8b288c9755846
  migration_sha256: d633f7fe10b333465790bbe7fd61ed5c1aa7af470457cdebd9f1c03935932d0c
migration_source: .agents/agent-docs/features/F_20261203_2023_external-leader-native-fork.md
migration_revision: 517d3dffb1a7368ed02e4a32b9d00109243743d0
migration_blob: 0aa5f7c6a5ece7a15630ea249fc8b288c9755846
migration_sha256: d633f7fe10b333465790bbe7fd61ed5c1aa7af470457cdebd9f1c03935932d0c
---

# 外部 Leader 下从原生队友 fork

## 关联依据

- 设计：[D-20261110-1839-leader-external-harness](../designs/active/D_20261110_1839_leader-external-harness/design.md)（D-02 曾决定外部 Leader 不带 fork）。
- spec：S_27 不变量 17 修订。
- 日期：2026-12-03。
- 实际实施范围：`leader.cli_agent` 非空的团队可开 `enable_fork`；fork 来源限定为进程内原生队友。

## 背景

首版外部 Leader（F_20261110_1851）以 spec 校验拒绝 `enable_fork`，理由是 fork 要对本地 DeepAgent 对话做快照，
而外部 Leader 没有。这个理由只覆盖"以 Leader 为来源"：fork 的捕获与注入都在 Leader 进程的 `TeamAgent` 上完成，
来源为其他成员时经 `_spawn_manager.lookup_inprocess_agent` 取到进程内原生队友的 DeepAgent，新成员在
`_on_teammate_created` 中注入，与 Leader 自己跑什么 harness 无关。整体拒绝让外部 Leader 拉起的原生队友之间也无法共享上下文。

## 方案

- `_validate_leader_cli_agent` 不再拒绝 `enable_fork`。
- `TeamBackend` 新增构造参数 `leader_forkable`（configurator 按 `spec.leader.cli_agent is None` 传入）、
  查询 `leader_forkable()` 与 `fork_source_error(fork_source)`：Leader 不可作来源时，省略 `fork_source`
  （默认即 Leader）或填 Leader 名都返回错误文本。
- `spawn_teammate` 与 `spawn_expert` 在登记成员行**之前**调用 `fork_source_error`，拒绝的调用不留成员；
  `capture_expert_fork` 也做同样检查作为兜底。
- 外部 Leader 的工具集只排除 `checkpoint`，保留 `list_checkpoints`：快照由队友自己打，Leader 要能核对后再 fork。
- 描述文案：两个工具在 Leader 不可作来源时改用 `fork_source_member_only` 参数说明，并经新的 capability 槽
  `fork_member_source`（`spawn_teammate`）/ `spawn_expert_fork_member_source`（`spawn_expert`）补一段覆盖规则；
  Leader 可作来源时两个槽省略，原生 Leader 的描述逐字不变。

## 放弃的方案

- **为外部 Leader 单独维护一套 fork 文案**：会和原生 Leader 的 `fork_usage` 长期漂移；追加一个覆盖槽只写差异。
- **外部 Leader 下把 `fork_source` 设为 schema 必填**：`required` 只约束 LLM，MCP / Dynamic Tools 调用不一定校验，
  仍需 `invoke` 拒绝；单靠运行时校验即可，schema 保持与原生 Leader 同形。
- **以 Leader 为来源时复用外部会话 fork（F_115）**：语义是复制 provider 会话而不是注入 DeepAgent 消息，
  属于另一项能力，本次不做。

## 验证

- 新增单测：`test_external_leader.py::test_leader_with_fork_forks_only_from_native_teammates`；
  `test_tool_expert.py` 中 `test_cli_leader_rejects_forking_from_itself`（省略来源 / 填 Leader 名，两个工具都在登记前拒绝）、
  `test_cli_leader_forks_a_teammate_from_a_native_source`、`test_fork_prose_follows_whether_the_leader_can_be_a_source`（cn / en）。
- 删除 `test_spec_rejects_a_leader_harness_the_team_cannot_host` 中 `enable_fork` 一例。
- `pytest -m level0 tests/unit_tests/agent_teams/`：1749 通过、11 跳过、1 xfail。

## 遗留

- 未用真实 Claude / Codex CLI 跑过外部 Leader 的 fork 全流程。
- 以 Leader 自身为来源仍不支持（见放弃的方案第三条）。
