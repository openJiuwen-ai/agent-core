---
id: B_20261204_0954_verification-off-leader-still-told-about-reviewers
title: 任务验证关闭后，Leader 与成员的准则和工具描述仍大段讲验证者
type: B
author: alan_cheng
author_email: chengshuo5@huawei.com
modules:
  - openjiuwen/agent_teams
files:
  - openjiuwen/agent_teams/prompts/sections.py
  - openjiuwen/agent_teams/prompts/cn/dispatch_scheduled_leader.md
  - openjiuwen/agent_teams/prompts/en/dispatch_scheduled_leader.md
  - openjiuwen/agent_teams/prompts/cn/task_state_scheduled_unreviewed.md
  - openjiuwen/agent_teams/prompts/en/task_state_scheduled_unreviewed.md
  - openjiuwen/agent_teams/tools/tool_task.py
  - openjiuwen/agent_teams/tools/tool_team.py
  - openjiuwen/agent_teams/tools/locales/descs/cn/task/create_task_scheduled.md
  - openjiuwen/agent_teams/tools/locales/descs/en/task/create_task_scheduled.md
  - openjiuwen/agent_teams/rails/team_policy_rail.py
  - openjiuwen/agent_teams/spawn/external_leader.py
  - openjiuwen/agent_teams/extensions/policy.py
  - openjiuwen/agent_teams/extensions/models.py
  - openjiuwen/agent_teams/prompts/cn/teammate_policy.md
  - openjiuwen/agent_teams/prompts/cn/teammate_policy_external.md
  - openjiuwen/agent_teams/prompts/cn/dispatch_scheduled_teammate.md
  - openjiuwen/agent_teams/prompts/cn/human_agent_policy.md
  - openjiuwen/agent_teams/tools/tool_factory.py
  - openjiuwen/agent_teams/schema/team.py
  - openjiuwen/agent_teams/schema/blueprint.py
  - openjiuwen/agent_teams/external/descriptor.py
  - openjiuwen/agent_teams/external/client.py
  - openjiuwen/agent_teams/external/cli_agent/spawn.py
  - openjiuwen/agent_teams/spawn/external_cli_spawn.py
  - openjiuwen/agent_teams/agent/spawn_manager.py
  - openjiuwen/agent_teams/agent/agent_configurator.py
  - tests/unit_tests/agent_teams/test_spawn_manager_worktree.py
  - openjiuwen/agent_teams/message_template.py
  - openjiuwen/agent_teams/prompts/cn/scheduler_task_start.md
  - openjiuwen/agent_teams/prompts/cn/scheduler_task_resume.md
  - openjiuwen/agent_teams/prompts/cn/passive_task_assigned.md
  - tests/unit_tests/agent_teams/test_message_template.py
  - tests/unit_tests/agent_teams/test_team_policy_rail.py
  - tests/unit_tests/agent_teams/tools/test_tool_variants.py
designs: []
design_note: 沿用既有 capability 槽门控（编辑规则 2：能力关掉时文案跟着消失、gate 与工具同源），新增一个 gate 信号，无需独立设计。
---

# 任务验证关闭后，Leader 与成员的准则和工具描述仍大段讲验证者

## 现象

swarm 配置 `dispatch_mode: scheduled`、`enable_task_verification: false`，Leader 跑在 Claude Code 上（framework 建队）。
Leader 首条输入的 `<team-policy>` 里仍有「验证者类型与分配」「三种验证者」「打分表编写指南」「验证者与验收交接」「升级处置流程」等整节，
任务下发列表写着「每个关键交付任务必须指派 1~N 个 reviewer」，状态机含 `in_review` 与验证边；
`create_task` 描述还写「reviewer（每个任务需要至少 1 个）」。
成员侧同样：`teammate_policy` 的状态机含 `in_review`、「验证闸」规则与「当你是验证者时」整段，调度成员模板讲送审与打回，
成员工具集里仍有 `verify_task` 与 `view_task(action=in_review)`；调度器的开工通知还会给没有验证者的任务渲染「该任务的验证者：。提交后由调度框架转交验收」。

## 根因

`build_leader_policy_disclosure` / `build_team_static_sections` 只按 `dispatch_mode` 选模板，从不读任务验证开关。
`dispatch_scheduled_leader.md` 把开关交给模型自己判断（「开关为关时跳过本节」），但模型并不知道开关的值。
工具侧 `create_task`（scheduled 形态）/ `update_task` 只在写库时静默剥掉 reviewer，schema 与描述照常暴露 verify 闸；
`build_team` 的 `enable_task_verification` 在配置为 false 时也无可选择却照常暴露。
成员模板与成员工具集同样不读开关。这违反了 prompts 编辑规则 2：能力关掉时，讲这个能力的文案必须跟着消失。

## 修复

- `dispatch_scheduled_leader.md` 拆出三个 capability 槽 `{{review_rules}}` / `{{review_escalation}}` / `{{review_guide}}`，
  分别由 `dispatch_scheduled_leader_review_rules.md` / `…_review_escalation.md` / `…_review.md` 填充；关闭时全空。
  删除「开关为关时跳过本节」之类交给模型判断的说明。
- 新增 `task_state_scheduled_unreviewed.md`：关闭验证时的调度状态机，无 `in_review`、无验证边。
- `build_team_dispatch_section` / `build_team_task_state_section` / `build_team_static_sections` /
  `build_leader_policy_disclosure` 新增 `task_verification`（默认 True，行为不变）；`build_team` 结果、
  framework 建队的 `<team-policy>`（`TeamPolicyRail` 与外部 Leader 各一处）与扩展链（`TeamPolicyContext.task_verification`）
  都传 `TeamBackend.task_verification_enabled()`。
- 工具侧同源门控：`create_task`（scheduled 形态）的 `reviewer` / `max_review_rounds` 与新槽 `{{create_task_review_fields}}`、
  `update_task` 的同名属性与 `{{update_task_verify_gate}}`、`build_team` 的 `enable_task_verification` 与 `{{build_team_verify_gate}}`
  在构造期读同一个值；`create_task` / `update_task` 对偷传的验证参数在写库前报错，`build_team` 保持静默收窄并回带生效值。
- 成员侧：`teammate_policy` / `teammate_policy_external` 拆出 `{{verify_state}}` / `{{verify_gate_rule}}` / `{{reviewer_duty}}`
  （填 `teammate_verify_gate_rule.md` / `teammate_reviewer_duty.md`），`human_agent_policy` 拆出 `{{reviewer_duty}}`
  （填 `human_agent_reviewer.md`），`dispatch_scheduled_teammate` 拆出 `{{review_outcome}}`（填 `dispatch_scheduled_teammate_review.md`），
  由 `build_team_role_section` / `build_team_dispatch_section` 按 `task_verification` 填充。`hitt_human_agent` 的禁用工具示例不再点名 `verify_task`；
  `view_task` / `member_complete_task` 描述里顺带提到验证的措辞改为中性。
- 成员工具：开关为假时工厂减掉 `verify_task`；`view_task` 去掉 `in_review` action、对应描述槽 `{{view_task_in_review}}` 与状态过滤里的 `in_review`。
- 调度器交接消息：`scheduler_task_start` / `scheduler_task_resume` / `passive_task_assigned` 的验证者行改为计算字段
  `task.review_line`（`message_template._review_line`），任务没有验证者时为空串，整行不出现。
- 开关来源：成员读**团队的生效值**（`team_info.enable_task_verification`，Leader 在 `build_team` 里可把 spec 上限收窄）。
  Leader 拉起成员时 `SpawnManager.build_context_from_db` 与 `team_desc` / `team_prompt` 同路把它读进
  `TeamRuntimeContext.team_task_verification`；成员的 `TeamBackend`、外部 CLI 成员的系统提示词与 member-scope 描述符
  （`TeamJoinDescriptor.enable_task_verification`）都经 `ctx.task_verification(spec 值)` 取用，团队行尚不存在时回退 spec 配置。

## 回归证据

- `test_team_policy_rail.py::test_scheduled_leader_policy_drops_every_reviewer_passage_when_verification_is_off`（cn / en）、
  `test_verification_flag_leaves_autonomous_policy_unchanged`。
- `test_tool_variants.py::test_verification_off_drops_the_verify_gate_from_every_leader_tool`、
  `test_verification_off_rejects_smuggled_verify_gate_arguments`、
  `test_build_team_reports_verification_off_and_discloses_no_reviewer_policy`。
- `test_team_policy_rail.py::test_member_prompt_drops_the_verify_gate_when_verification_is_off`（cn/en × 自主/调度 × 原生/外部）、
  `test_human_agent_prompt_drops_the_reviewer_duty_when_verification_is_off`；
  `test_tool_variants.py::test_member_review_tools_follow_task_verification`；
  `test_message_template.py::test_start_handoff_names_reviewers_only_when_the_task_has_them`；
  `test_spawn_manager_worktree.py::test_member_context_carries_the_teams_task_verification` 与无团队行回退 spec 的用例。
- 工具集默认值随之变化：测试夹具未开验证的成员不再有 `verify_task`（`test_mcp_server.py` / `test_client.py` / `test_hitt.py` 期望已更新）。
- 手动渲染：scheduled 准则在验证关闭时由 11784 字缩到 7205 字（cn），不含 reviewer / `in_review` / 验收升级。

## 遗留

无。
