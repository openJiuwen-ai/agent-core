# rails

DeepAgent 护栏扩展。Rails 在 `BEFORE_MODEL_CALL`、`AFTER_MODEL_CALL`、`BEFORE_TOOL_CALL`、`AFTER_TOOL_CALL` 等生命周期事件上注入行为，由 `DeepAgent._register_rail_selective` 自动路由到内层 ReActAgent 或外层 DeepAgent。

---

## 基类

### class DeepAgentRail

```python
class DeepAgentRail(AgentRail): ...
```

所有 DeepAgent 专用 Rail 的基类。提供 `set_sys_operation()` 和 `set_workspace()` 注入方法。

---

## 内置 Rails 一览

| Rail | 说明 |
|---|---|
| `SecurityRail` | 安全护栏，强制执行文件路径作用域、输入清理和安全策略。工厂函数默认注入 |
| `TaskPlanningRail` | 任务规划护栏，在 `BEFORE_TASK_ITERATION` 时生成/更新 `TaskPlan` |
| `TaskCompletionRail` | 任务完成护栏，构建 `StopConditionEvaluator` 链，决定外层任务循环何时停止 |
| `ContextEvolutionRail` | 任务记忆护栏，在迭代后总结轨迹并写入长期记忆 |
| `MemoryRail` | 记忆护栏，管理工作区内的记忆读写和日常记忆归档 |
| `JiuwenMemoryRail` | 对接宿主提供的外部记忆 provider，将中断前的请求与交互回答合并后沉淀 |
| `SubagentRail` | 子智能体护栏，通过 `enable_async_subagent` 参数区分同步/异步模式；同步模式注册 `TaskTool`，异步模式注册 `session` 工具|
| `SkillUseRail` | 技能使用护栏，支持 `auto_list` 懒加载与 `all` 模式；配合 agent 级 `tools`/`mcps` 支持技能门控的工具按需披露（注册侧 `skill_gated` 声明隐藏 + `SKILL.md` 的 `metadata.include_tools` 声明预激活）；可挂载到直接配置的 ReActAgent，[用法与示例](../../../高阶用法/Agent%20Skills.md#在直接配置的-reactagent-中懒加载-skills)、[技能门控工具披露](../../../高阶用法/技能门控工具披露.md) |
| `SkillEvolutionRail` | 普通技能演进护栏，从轨迹或用户请求中生成已有普通 skill 的经验记录，并可在审批后通过 `EvolutionStore` 持久化；主动 review 通过 Rail 自有的 `evolve_review_task` 运行 |
| `AskUserRail` | 用户交互护栏，拦截 `ask_user` 工具调用并生成 HITL 中断 |
| `ConfirmInterruptRail` | 确认中断护栏，在危险操作前请求用户确认 |
| `BaseInterruptRail` | 中断基类护栏，`AskUserRail` 和 `ConfirmInterruptRail` 的公共基类 |
| `SysOperationRail` | 文件系统护栏，注册文件系统与 Shell 工具（ReadFile、WriteFile、EditFile、Glob、Grep、ListDir、Bash）。`read_only=True` 只移除写入/编辑/代码工具，Bash 仍可改动文件；需要真正只读（如审查类 Agent）时再加 `allow_shell=False` |
| `ContextEngineeringRail` | 上下文工程护栏，在模型调用前动态调整上下文窗口 |
| `HeartbeatRail` | 心跳护栏，周期性写入 HEARTBEAT.md 状态文件 |
| `ProgressiveToolRail` | 渐进式工具护栏，根据需要动态暴露/隐藏工具，控制可见工具数量 |
| `TeamSkillCreateRail` | 团队技能创建护栏，自动检测多 Agent 协作模式并建议创建团队技能 |
| `TeamSkillEvolutionRail` | 使用聚合 team trajectory 演进已有 team skill，并通过审批治理经验记录 |
| `TeamSkillRail` | `TeamSkillEvolutionRail` 的兼容 alias，使用聚合 team trajectory 演进已有 team skill，并通过审批治理经验记录 |
| `TrajectoryRail` | 为每次完成的 Agent invoke 归档一条 canonical trajectory |
| `MultimodalContextSummarizerRail` | 多模态截图归档护栏，把较早截图消息中的图像替换为固定占位文本（`ARCHIVED_SCREEN_PLACEHOLDER`），保留最近 `screenshots_to_keep` 条（默认 3）；`name` 属于 `protected_user_message_names` 的消息不替换。桌面子智能体使用 还会停止发送较早模型调用步骤中的文件、音频与视频。一次模型调用产生的多个并行工具结果计为一步。设置 `tool_images_only=True` 时，只统计并清理工具返回的图片和工具消息中的附件。 |

---

## 事件路由

Rails 的回调根据事件类型自动路由：

| 事件类型 | 路由目标 |
|---|---|
| `BEFORE_MODEL_CALL`、`AFTER_MODEL_CALL`、`ON_MODEL_EXCEPTION` | 内层 ReActAgent |
| `BEFORE_TOOL_CALL`、`AFTER_TOOL_CALL`、`ON_TOOL_EXCEPTION` | 内层 ReActAgent |
| `BEFORE_INVOKE`、`AFTER_INVOKE` | 外层 DeepAgent |
| `BEFORE_TASK_ITERATION`、`AFTER_TASK_ITERATION` | 外层 DeepAgent |

## 交互式对话的外部记忆

`JiuwenMemoryRail` 或 `JiuwenMemoryCodingRail` 与 `AskUserRail` 一起挂载时，将原始请求、用户补充和已接受的提问回答
作为一个逻辑轮次，在最终回复后提交一次 `sync_turn`。连续中断期间只暂存；恢复调用需沿用
同一个 Session 或 `conversation_id`。普通新任务不会继承已结束轮次的材料。

暂存用户文本最多 16,000 字符，超限保留原请求首尾和最近能放入的完整问答，并标记截断。
Work 每个 Rail、Coding 每个挂载 Agent 最多缓存 128 个会话；30 分钟未活动的记录在后续前台调用中淘汰。
Coding 即使共用 Provider 也分别保留各 Agent 的未完成轮次；卸载只清理对应 Agent。
暂存不持久化，rail 重建、进程重启或 Work 调用 `end_session()` 后无法续接此前未完成轮次。
记忆服务的抽取、超时和失败处理仍由既有 provider 链路负责。

## 在线 Skill 演进

普通 skill 和 team skill 演进共享下游生命周期：

```text
signals -> local apply preview -> pending approval 或 auto-approved -> EvolutionStore persistence -> projection
```

建议优先使用配置函数，确保 review 依赖共享：

- `configure_skill_evolution(...)`：普通 skill 演进。
- `configure_skill_evolution(..., team=True)`：team/swarm 演进。
- `configure_skill_evolution_runtime(...)`：为已经初始化的 Agent 立即注册演进 Rails。
- `unconfigure_skill_evolution(...)`：移除已配置的演进 stack。

- 普通 `SkillEvolutionRail` 见 [`skill_evolution_rail`](./evolution/skill_evolution_rail.md)。
- `TeamSkillCreateRail`、`TeamSkillEvolutionRail` 和 `TeamSkillRail` 兼容 alias 见 [`team_skill_evolution_rail`](./evolution/team_skill_evolution_rail.md)。
- 按 invoke 归档 canonical trajectory 见 [`trajectory_rail`](./evolution/trajectory_rail.md)。
- 演进 host events 以 `OutputSchema` 缓存在 rail 中。canonical drain API 是 `drain_pending_host_events()`；`drain_pending_approval_events()` 是兼容 wrapper。
