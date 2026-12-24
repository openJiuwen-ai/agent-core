---
id: B_20261221_1642_skill-refresh-shared-subagent-rail
title: 子代理共享 SkillUseRail 导致 Skill 刷新失败
type: B
author: william9200000
author_email: wangchen309@h-partners.com
modules:
  - openjiuwen/harness/rails/skills
  - openjiuwen/agent_teams/rails
files:
  - openjiuwen/harness/rails/skills/skill_use_rail.py
  - openjiuwen/agent_teams/rails/team_skill_use_rail.py
  - tests/unit_tests/harness/test_skill_rail.py
  - tests/unit_tests/harness/test_deep_agent.py
  - tests/unit_tests/agent_teams/test_team_skill_use_rail.py
designs: []
design_note: 用户确认跳过独立设计，按现有 create_subagent 的 fork_for_agent 分发做最小修复。
---

# 子代理共享 SkillUseRail 导致 Skill 刷新失败

## 现象与影响

[JiuwenSwarm #8679](https://gitcode.com/openJiuwen/jiuwenswarm/issues/8679) 在工作模式单 Agent 下偶现失败。触发 query 为「帮我创建两个 subagent，分别查询上海和杭州今日天气」。主 Agent 并行拉起两个 general-purpose 子代理后，第 2 轮模型调用中止，报错 `Skill refresh did not complete in the current model call context`，并被包装为 `AbortError [110600]`。

失败点在主 Agent 第 2 轮 `SkillUseRail.before_model_call` → `_sync_skill_prompt_and_attachment(wait_for_view=True)` → `_await_current_skill_view()`。`_has_current_skill_view()` 要求最近一次提交的 token、语言和读路径都匹配当前调用。`_await_current_skill_view` 只重试一次，对不上就抛错。

## 关联设计与当前契约

无独立 D。依据 [S_04](../../specs/harness/S_04_rails-contract.md) 的 rail 生命周期：rail 是有状态长生命周期实例，按对象身份管理。`DeepAgent.create_subagent` 已对 spec 中的每个 rail 调用 `fork_for_agent()`；没有该方法时复用原对象。`PackageSkillRail` 与 `AgentObservabilityRail` 已按此复制。本次把同一契约补到 `SkillUseRail`。

## 根因与修复决策

父 Agent 与 GP 子代理共用同一个 `SkillUseRail` 实例。子代理 `init()` / 首次扫描会改绑 prompt builder、推进 `_scan_seq`、改写 `_cached_read_scope`。主 Agent 第 2 轮再等自己的 skill view 时，看到的是被孩子改过的状态，一次重试后失败。

最小修复只让现有 fork 分发生效：

- `SkillUseRail.fork_for_agent()` 返回新实例，只复制构造配置，不复制扫描缓存、pending refresh、prompt builder、已注册 tool card 或 sys_operation 绑定。
- `TeamSkillUseRail.fork_for_agent()` 覆盖基类实现，返回仍持有同一 `visibility_provider` 的 team rail。基类 fork 若直接构造 `SkillUseRail`，会丢掉成员可见性过滤。

未采纳的更大改动：给每次 spawn 分配独立 `tool_owner_id`、改 `AgentCard.id`、增加 `_await_current_skill_view` 重试、改 jiuwenswarm 装配。这些不改变本次 `RuntimeError` 的抛出点。两个 GP 子代理共用 `AgentCard.id`、互相覆盖 `skill_tool` 是伴随问题，日志里子代理随后仍完成了自己的模型调用。

## 回归证据与适用范围

候选：当前工作区相对 `0.1.23_1221` / `bcaf805fb` 的未提交改动。环境：Windows，Python 3.11.4，`uv sync --extra observability` 后的仓库 `.venv`。

已执行：

```text
uv run pytest tests/unit_tests/harness/test_skill_rail.py tests/unit_tests/harness/test_deep_agent.py tests/unit_tests/agent_teams/test_team_skill_use_rail.py tests/unit_tests/harness/test_builtin_subagent_sys_operation.py tests/unit_tests/harness/test_subagent_rail.py -q
```

结果：210 passed。新增覆盖：

- `test_skill_use_rail_fork_for_agent_copies_config_not_runtime_state`
- `test_forked_skill_rails_refresh_concurrently_in_their_own_read_scope`
- `test_create_subagent_forks_inherited_skill_use_rail`
- `test_fork_for_agent_keeps_visibility_provider`

未执行：产品侧原 query、`test_work_agent_143` 录屏用例、jiuwenswarm 集成。仓内单测证明 `create_subagent` 后子 rail 不再是父实例，且父 rail 与两个 fork 子 rail 可在不同读路径下并发 `before_model_call`。这不能代替宿主端到端验收。

## 防错模式与资料同步

有状态 rail 被 subagent spec 复用时必须实现 `fork_for_agent`，只复制构造配置。子类若增加构造依赖，必须覆盖该方法并返回同类型实例。已写入 [S_04](../../specs/harness/S_04_rails-contract.md) 不变量 20、`openjiuwen/harness/rails/AGENTS.md` 与 `openjiuwen/agent_teams/AGENTS.md`。

## 遗留与后续

- 两个 GP 子代理仍可能共用 `AgentCard.id`，并发注册同名 `skill_tool`。这不是本次 abort 的抛出点，需另开修复。
- `RSISkillUseRail` 未覆盖 `fork_for_agent`；当前 RSI 装配会从子代理 rails 中去掉该 rail，不在本次范围内。
- 产品侧原失败用例待宿主复验。
