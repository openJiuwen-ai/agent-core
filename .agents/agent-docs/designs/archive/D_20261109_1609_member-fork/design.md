---
id: D-20261109-1609-member-fork
type: D
title: Team 成员 Fork 与上下文继承
slug: member-fork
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
tags:
- team
- fork
- context-inheritance
- checkpoint
scope: Team 原生成员 Fork、命名检查点与进程内上下文继承
related: []
files: []
path_topic: member-fork
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team 成员 Fork 与上下文继承

## 1. 设计定位与阅读说明

本文依据当前代码与历史实施记录补录 Team 成员 Fork 的设计边界。重点是源上下文如何取得、命名检查点如何保存、以及目标成员如何接收历史并维持自己的身份。历史实施与验证证据见第 11 节。

## 2. 背景、目标与范围

Leader 可以创建一个拥有独立角色和会话的新成员，并让它接续 Leader 或指定成员已经完成的对话工作。实时 Fork 适用于沿用完整历史，命名检查点适用于从已知消息位置选择或压缩上下文。

范围覆盖 Team 原生成员的创建工具、按团队保存的检查点、进程内消息注入和目标成员的身份提示。成员注册、权限和任务派发继续使用既有 Team 机制。SwarmFlow 会话分支采用自己的会话接口与裁剪规则，作为背景见第 11 节。

## 3. 设计约束、假设与待决问题

- Fork 是蓝图显式启用的可选能力。继承对象是源成员的对话历史，目标角色、工具及权限按目标成员配置解析。
- 命名检查点依赖源成员的消息序列，保存的是位置和归属信息。后续捕获仍需取得源消息。
- 历史消息只通过进程内成员启动路径注入。子进程和外部成员的启动继续走各自的契约。

## 4. 总体方案与设计取舍

1. Team 工具解析 Fork 请求，按目标成员登记一次性启动参数。成员创建回调消费参数并解析源成员。
2. 源成员的消息被编码成 `ForkContext`，按模式保留、截断或准备压缩。源端系统消息在捕获时剔除。
3. 进程内启动在目标首次执行任务前初始化新上下文并注入消息。目标成员渲染自己的身份，并在适用时附带来源转换提示。
4. Leader 将命名检查点合并到团队会话状态，复用现有轮次持久化与恢复链路。保存位置可避免为每个名称重复保存整段历史。

## 5. 详细设计

### 5.1 接口与能力控制

- `enable_fork` 默认关闭。关闭时工具集移除 `checkpoint` 和 `list_checkpoints`，`spawn_teammate` 不暴露 Fork 参数，直接传入 Fork 参数会被拒绝。
- `spawn_teammate` 支持 `fork=true` 或用检查点名称作为 `fork`，可选 `fork_source` 和 `fork_mode`。默认源为 Leader。指定其他成员时，必须能从其进程内句柄取得源实例。
- `checkpoint` 接受名称和可选描述，记录工具调用时的消息位置。Leader 与进程内成员共享同一命名空间，重复创建返回已有记录的归属和描述。Leader 可用 `list_checkpoints` 查询这个共享空间。非 Leader 成员成功创建后尝试发布 `CHECKPOINT_CREATED`，Leader 将其渲染为无需回复的公告。公告不会把记录注册到 Leader 的命名空间。

依据 [蓝图配置](../../../../../openjiuwen/agent_teams/schema/blueprint.py)、[工具装配](../../../../../openjiuwen/agent_teams/tools/tool_factory.py)和[成员工具](../../../../../openjiuwen/agent_teams/tools/tool_member.py)。

### 5.2 命名检查点的状态与恢复

检查点记录包含 `count`、`description`、`created_by`。Leader 自己的工具和进程内成员的工具都经 Leader 回调写入。Leader 将整份命名映射镜像到 `state["teams"][team_name]["checkpoints"]`，保留同一团队桶的其他字段。镜像需要已绑定的团队会话与团队名称，失败时只记录日志。工具不单独触发 `flush_checkpoint()`，正常轮次收尾经 `post_run` 提交当前状态。能否跨进程重启恢复取决于配置的 checkpointer 和实际提交结果，内存后端只支持同进程内的会话重载。

冷恢复时 `recover_from_session` 在已加载的会话中读取当前团队的映射，后续进程内成员共享恢复后的字典。`persist_leader_config` 重写团队桶时保留已有的检查点映射。旧整数位置读成带空描述和空创建者的记录，无法解析的条目跳过。子进程成员缺少 Leader 回调，工具可用时写入该成员的 `TeamBackend` 本地字典，不进入上述持久化与冷恢复链路。

依据 [Leader 写入与恢复](../../../../../openjiuwen/agent_teams/agent/team_agent.py)、[本地存储回退](../../../../../openjiuwen/agent_teams/tools/team.py)、[状态兼容读取](../../../../../openjiuwen/agent_teams/runtime/metadata.py)、[轮次提交](../../../../../openjiuwen/core/session/agent_team.py)和[恢复管理](../../../../../openjiuwen/agent_teams/agent/recovery_manager.py)。

### 5.3 捕获、截断和压缩

捕获优先读取源成员的实时上下文。只有实时读取抛出异常，才尝试读取已解析源成员的绑定子会话中保存的消息。实时读取返回空结果时不触发回读。进入继承前移除 `SystemMessage`，按消息编码保留其余历史。

| 方式 | 行为 |
|---|---|
| `fork=true` 或命名 Fork 的 `full` | 继承完整可用历史，忽略检查点位置。 |
| `before`，命名 Fork 的默认模式 | 保留检查点前的历史。若边界紧跟发起工具调用的助手消息，则补齐连续的工具结果。 |
| `after` | 保留检查点起的历史，移除没有对应助手调用的开头工具结果。 |
| `keep_before_compact_after` | 保留前段并压缩后段，前段保留检查点调用的对应工具结果。 |
| `keep_after_compact_before` | 压缩前段并保留后段。保留段直接从切点开始，当前实现未执行 `after` 裁剪时的孤立工具结果清理。 |

裁剪只使用 `0 <= count < 消息数` 的位置。压缩只使用 `0 < count < 消息数` 的位置。超出各自范围时保留完整捕获。压缩在目标的进程内启动路径中执行。摘要模型不可用、未返回响应或调用失败时，摘要辅助函数返回相应说明，说明替代被压缩段并与保留片段一起写回。

依据 [捕获与边界处理](../../../../../openjiuwen/agent_teams/fork.py)和[分段压缩](../../../../../openjiuwen/agent_teams/fork_compact.py)。

### 5.4 失败回退

| 情况 | 启动行为 |
|---|---|
| 需要检查点位置，但名称不存在，或已知创建者与选定源成员不一致 | 记录警告并尽力向 Leader 发送带可用名称的消息。源仍能提供历史时，继承选定源的完整可用历史。显式 `full` 不使用位置。旧记录创建者为空时跳过归属比较。 |
| 无法解析源成员，或实时和持久化来源均无法提供上下文 | 按普通成员启动，不注入历史。源解析或捕获异常写入日志。空捕获也不会注入消息或设置来源字段。 |

以上回退发生在分派启动前的源解析与捕获阶段。目标上下文初始化或摘要以外的压缩步骤若抛错，会沿成员启动链路传播。

### 5.5 进程内注入与身份转换

仅 `spawn_mode="inprocess"` 的原生成员启动分支接收 `fork_from`。它将继承消息写入目标的独立上下文，按需压缩后再启动成员。启用 Fork 与选择子进程模式可以同时配置。子进程启动载荷可以携带运行时字段 `fork_source`，但不传递 `fork_from` 的消息；外部 `cli_agent` 不接受这组本地 Fork 参数。

捕获非空时，启动回调在分派前设置 `fork_source`。启用 Fork 且本次需要投递自身身份时，成员渲染带能力声明的 `<identity>`。若 `fork_source` 非空，再嵌入 `<identity-conversion>`，提示目标以自身身份、私有约定和工作区执行。保留在历史中的旧身份正文不会因身份转换而被单独重写。关闭 Fork 时沿用原身份渲染。单凭 `fork_source` 无法判断历史消息是否已注入，也不改变目标的角色或工具权限。

依据 [进程内启动](../../../../../openjiuwen/agent_teams/spawn/inprocess_spawn.py)、[启动分派](../../../../../openjiuwen/agent_teams/agent/spawn_manager.py)、[子进程载荷](../../../../../openjiuwen/agent_teams/agent/payload.py)和[身份渲染](../../../../../openjiuwen/agent_teams/team_context.py)。

## 6. 影响面与实施设计

实现按上下文继承、检查点持久化、身份转换三个职责拆分，分别由第 11 节列出的实施记录追溯。工具契约、运行时和会话恢复说明分别见[团队工具契约](../../../specs/agent_teams/S_08_team-tools-contract.md)、[成员创建与流式执行](../../../specs/agent_teams/S_05_member-spawn-and-stream.md)和[团队会话与恢复](../../../specs/agent_teams/S_04_session-and-recovery.md)。

## 7. 兼容与迁移

保留未启用 Fork 的团队行为与旧整数检查点读取。补录设计只新增对既有实施记录的关联，历史编号与记录中的验证证据继续沿用。

## 8. 验证设计与通过条件

- 未启用时，工具和参数不暴露，直接传入 Fork 参数也被拒绝。
- Leader 与进程内成员在共享空间遇到同名检查点时保留原记录。提交后的状态可按团队恢复名称、描述、位置和创建者，旧整数记录仍可读取。子进程本地记录不应出现在 Leader 的清单中。
- 截断和压缩方向与模式匹配。`before` 与保留前段的压缩保住边界工具结果，`after` 裁剪移除开头的孤立结果。
- 检查点失配且源可读时继承完整历史，源不可用时正常创建普通成员。
- 目标按自己的身份和权限运行，来源提示与历史消息注入按各自的条件生效，子进程载荷不携带历史消息。

## 9. 设计风险与已知限制

检查点位置随源上下文变化。位置越界时保留完整历史，无法从位置重新构造当时的消息内容。命名检查点的落盘依赖正常轮次收尾；保留的原始对话也可能带有源身份文本，目标提示需要明确当前身份。

## 10. 按日期记录的评审与设计修订

本稿依据现有代码与实施记录补录。历史审批和验收没有补记。

- 2026-11-09，本会话用户确认设计正文，并同意按当前代码已实现的范围归档。实施与历史验证依据见第 11 节的三份 F。

## 11. 参考与交接

### 直接实施

- [F_75 · F_20261107_1732_agent-teams-fork-context-inheritance](../../../features/agent_teams/F_75_fork-context-inheritance.md)。对应 Team 成员 Fork 的上下文捕获、按命名位置裁剪及进程内注入。
- [F_76 · F_20261107_1732_agent-teams-fork-checkpoint-persistence](../../../features/agent_teams/F_76_fork-checkpoint-persistence.md)。对应团队命名检查点的 Leader 写入、轮次持久化与冷恢复。
- [F_80 · F_20261107_1732_agent-teams-fork-identity-conversion](../../../features/agent_teams/F_80_fork-identity-conversion.md)。对应目标成员的身份转换提示及 fork_source 装配。

### 背景引用

- [Agent Teams 架构](../../../architecture/agent-teams/architecture.md)。
- SwarmFlow 复用上下文捕获和压缩基础能力，通过 `agent_session.fork` 和脚本侧 `keep_rounds` 管理会话分支。[SwarmFlow 有状态会话 Fork](../../active/D_20260817_swarmflow-session-fork/design.md)。
