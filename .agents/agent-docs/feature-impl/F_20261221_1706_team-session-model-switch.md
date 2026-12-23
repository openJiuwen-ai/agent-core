---
id: F_20261221_1706_team-session-model-switch
title: 团队跟随本次请求的会话模型：重建时换模型、原地替换、失败告警不再循环
type: F
author: hh0205
author_email: huanghao206@huawei.com
designs: []
design_note: 方案已在工作区外的设计文档中由需求方逐项确认（集群模式切换模型 设计方案，2026-12-14），未在本仓库登记独立设计；本记录归档 agent-core 侧的实际实施与决策。
modules:
- openjiuwen/agent_teams
- openjiuwen/core/runner
files:
- openjiuwen/agent_teams/agent/team_agent.py
- openjiuwen/agent_teams/agent/recovery_manager.py
- openjiuwen/agent_teams/agent/coordination/kernel.py
- openjiuwen/agent_teams/runtime/manager.py
- openjiuwen/agent_teams/runtime/metadata.py
- openjiuwen/agent_teams/harness/team_harness.py
- openjiuwen/agent_teams/harness/native_harness.py
- openjiuwen/agent_teams/tools/member_options.py
- openjiuwen/agent_teams/tools/database/member_dao.py
- openjiuwen/core/runner/team_runner.py
- tests/unit_tests/agent_teams/test_session_model_switch.py
- tests/unit_tests/agent_teams/harness/test_replace_model.py
path_date: '2026-12-21'
path_topic: team-session-model-switch
path_date_note: 保留原文件名、稳定 ID 或正文建档日期；固定 Git 原稿见 migration_revision / migration_blob。
path_time: '17:06'
path_time_note: 保留原稳定 ID 和原文件名的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261221_1706_team-session-model-switch.md
  migration_revision: 6dca98904ea812d1a267894586781fa31055cd9f
  migration_blob: 214b29d1ebc18c386513f43641c109aa545a1a8c
  migration_sha256: 911b0196df6afc4913333d56b9827f8bb15e8fea2034d03285f5889fef5953ab
- migration_source: .agents/agent-docs/features/F_20261221_1706_team-session-model-switch.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 214b29d1ebc18c386513f43641c109aa545a1a8c
  migration_sha256: 911b0196df6afc4913333d56b9827f8bb15e8fea2034d03285f5889fef5953ab
migration_source: .agents/agent-docs/features/F_20261221_1706_team-session-model-switch.md
migration_revision: 348ea4d2accf5d2122a728b02be9c56cd983904e
migration_blob: 214b29d1ebc18c386513f43641c109aa545a1a8c
migration_sha256: 911b0196df6afc4913333d56b9827f8bb15e8fea2034d03285f5889fef5953ab
---

# 团队跟随本次请求的会话模型

## 行为与边界

集群模式的会话使用用户选定的一个模型。模型不能用时，用户在页面上换一个模型再发消息，团队在新模型上继续工作。模型的替换和团队的重建在 agent-core 实现，页面规则和消息处理在 jiuwenswarm 实现。契约见 [S_06 运行时池与派发](../specs/agent_teams/S_06_runtime-pool-dispatch.md)（不变量 16、17）、[S_04 会话与恢复](../specs/agent_teams/S_04_session-and-recovery.md)（不变量 I-10）和 [S_18 harness 交互契约](../specs/agent_teams/S_18_harness-interaction-contract.md)。

消息带的模型与团队正在使用的模型不同时，按下表处理：

| 情况 | 处理 |
| --- | --- |
| 团队已暂停或已停止 | 重建团队，leader 和跟随旧模型的成员使用新模型 |
| 团队正在运行，没有 agent 在执行 | 原地替换：leader 和跟随旧模型的成员换成新模型，团队不重启 |
| 有 agent 正在执行一轮 | 等这一轮结束再替换；这一轮在旧模型上照常跑完 |
| 有 agent 在等待用户的回答或批准 | 不切换，返回 `busy` |
| 团队无法原地替换，例如有 agent 运行在三方运行时上，或有成员在另一进程运行 | 不切换，返回 `failed`；这类团队只能暂停后重建 |

原地替换的入口是 `Runner.switch_agent_team_model`。切换不了或者切换出错时，这条消息报错，团队保持原状。同一个团队的切换依次进行。模型调用失败时，leader 重试用尽后会停下，这时用户可以换一个模型。

页面上，会话不在处理中并且 leader 和所有成员都不在执行时，可以切换模型。定时任务、专家团和组织团队的会话保持原有规则。

## 实施决策

- 原地替换不经过 `DeepAgent.configure`，而是新增 `NativeHarness.replace_model`。前者会重复登记组件，只改模型名时也不更换模型客户端。
- 替换的顺序是先构建客户端、再改保存的记录、最后换运行中的 agent。出错时团队要么没有变化，要么仍在旧模型上，重新调用即可完成切换。
- 切换结果只有 `switched`、`busy`、`failed` 三种。
- 团队重建时通过 `pending_model_remap` 标记迁移仍指向旧模型的成员行，之后暂停、重启都不会回到旧模型。

## 验证

2026-12-21 在 Windows 上用最终代码验证。

- agent-core 相关的 13 组单元测试通过 1488 项。未通过的 3 项与本次改动无关：1 项在未改动的代码上同样失败，2 项依赖计时，单独运行时可以通过。
- jiuwenswarm 后端相关的 7 个测试文件通过 534 项，前端的测试和类型检查通过。
- 在用户的 6173 服务上用真实模型验证：模型中途失败后，带新模型的消息使团队原地替换并完成任务；团队执行中到达的带新模型的消息在当前这一轮结束后切换；团队暂停后由消息重建。用户也在页面上完成了这几种切换。
