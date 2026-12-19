---
id: D-20261110-0327-external-direct-access
type: D
title: Team 外部直连接入
slug: external-direct-access
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-10'
updated: '2026-11-10'
archived-date: '2026-11-10'
domain: protocol
modules:
- agent-teams
tags:
- external-access
- team-tools
scope: Team external client descriptor, CLI and MCP access scopes
related:
- D-20261110-0327-bridge-relay
- D-20261109-1431-external-harness-members
files: []
path_topic: external-direct-access
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team 外部直连接入

## 1. 设计定位与阅读说明

本文按当前实现还原独立进程直连 Team 的设计。F_21 记录直连客户端和两种前端，F_26 记录作用域拆分及成员工具复用。当前契约集中在 §5，历史记录仍按原样保存。

## 2. 背景、目标与范围

外部工具或 Agent 已有自己的进程和运行会话时，可持受信宿主提供的连接描述直接访问现有 Team 的消息与任务数据。操作者需要一套稳定的运维命令，外部成员则需要遵循队内同角色、同调度模式的协作工具契约。

范围包含连接描述、客户端绑定、`team-member` CLI 与独立 MCP 前端。团队内托管外部进程的启动、模型与能力装配由[外部 Harness 成员接入](../D_20261109_1431_external-harness-members/design.md)维护。只向远端转发文本的接入方式见[Team Bridge 成员与远端文本中继](../D_20261110_0327_bridge-relay/design.md)。

## 3. 设计约束、假设与待决问题

- 宿主先建立 Team 会话，并为直连方提供可信的连接描述、数据源和事件传输配置。`member` 应使用既有成员的 `member_name`，`operator` 可使用宿主分配的外部操作者标识。客户端使用描述中的名称读写消息和任务，连接入口未验证身份签名或成员名单，也不登记成员。
- `scope` 约束 CLI 和 MCP 暴露的操作面。直接访问 Python 客户端方法或共享数据库时，授权边界由宿主和数据层承担。
- 跨进程直连需共享可访问的持久化数据源，例如文件型 SQLite。进程内数据库适合单进程测试。

## 4. 总体方案与设计取舍

### 4.1 方案概览

`TeamJoinDescriptor` 传递连接和工具选型所需信息，`ExternalTeamClient` 绑定会话、消息与任务管理器，CLI 和 stdio MCP 在同一客户端之上按作用域分派。客户端复用团队存储与事件传输。

### 4.2 关键决策

- 将 `role` 与 `scope` 分开。`role` 提供客户端后端的身份角色，`scope` 决定前端操作面。`member` 工具始终按 `teammate` 选型。
- `operator` 使用显式命令或 MCP 工具目录。`member` 由团队的 `create_team_tools` 统一选型，CLI 在其中选取固定子集。

### 4.3 替代方案与排除理由

F_26 记录了让操作者也迁入原生工具工厂的备选方案。保留操作者接口能维持管理命令的稳定性，也能让成员工具继续随调度与队内能力变化。

## 5. 详细设计

### 5.1 描述、身份与作用域

- 连接描述包含 `team_name`、`session_id`、`member_name`、`role`、`scope`、`db_config` 和 `transport_config`，并携带语言、调度和成员模式、成员互发开关、子任务深度及工作区配置等选型信息。默认 `role` 为 `teammate`，默认 `scope` 为 `operator`。
- `team-member` CLI 按内联 JSON、描述文件、`OPENJIUWEN_TEAM_JOIN` 环境变量的优先级加载描述。`openjiuwen-team-mcp` 通过 stdio 提供服务，默认从同一环境变量读描述，在列出或调用工具时延迟连接，并在每次请求中重新绑定会话和语言。客户端在启动传输后用描述中的团队和成员身份构建 `TeamBackend`，绑定目标会话。`role` 可影响后端 `is_leader`，即使该字段为 `leader`，`member` 作用域仍按 `teammate` 构建前端工具。
- `hybrid` 传输用描述指定的 `external_publish_url` 发布事件，缺少 URL 时连接失败。该传输只提供发布能力，订阅式 inbox 监听需要支持订阅的传输。

### 5.2 工具可见性与调用

| 入口 | `operator` | `member` |
| --- | --- | --- |
| CLI | inbox、私信与广播、任务创建和标题或内容修改、任务查询与认领完成、成员查询 | 固定命令 `inbox`、`view_task`、`claim_task`、`send_message`。后三个命令调用实际选出的 TeamTools，当前模式未选出对应工具时拒绝调用 |
| MCP | 固定工具目录，含 `read_inbox`、消息操作、任务创建和标题或内容修改、任务查询与认领完成、成员查询 | 枚举 `client.tools` 的真实卡片与参数结构，调用真实工具并用其 `render_for_llm` 渲染结果。成员 MCP 不注册 `read_inbox` |

- `member` 将调度模式、成员模式和语言传给 `create_team_tools`，由后端配置提供成员互发及子任务约束。工具集显式排除 `checkpoint`。工作区工具可用时先挂载工作区管理器，再创建 TeamTools，以便工具说明取用工作区缓存。
- `operator` 工具通过客户端委托消息与任务管理器。更新任务只接受标题和内容，限待处理或阻塞任务。操作者前端未开放改派、取消或 Team 生命周期接口。独立 MCP 服务的 `scope` 参数只影响服务器说明，工具枚举和调用以实际客户端作用域为准。托管 CLI 可以复用这一成员侧 MCP 入口，宿主仍负责输入推送，独立 MCP 本身没有成员 inbox 推送或拉取工具。

### 5.3 收件与生命周期

CLI 的两种作用域都支持主动 `inbox` 和 `inbox --watch`。主动读取聚合当前身份的未读直发和可见广播，按时间排序并默认标记已读，同时返回任务板视图。`watch` 在可订阅传输上以消息或任务事件为触发，从共享存储读取并消费未读消息，把非空视图传给回调。当前 CLI 回调忽略这份视图并再次读取，可能漏显已被前一次读取标为已读的消息。

CLI 在命令结束时关闭客户端，停止自有传输并清理本地工具和管理器引用。stdio MCP 随连接断开结束服务，当前入口未显式调用 `ExternalTeamClient.close()`。已有 Team 和成员的生命周期仍由其运行宿主管理。

## 6. 影响面与实施设计

接入路径与 [Agent Teams 架构](../../../architecture/agent-teams/architecture.md)中的会话及团队工具边界一致。描述和绑定由 [`external/descriptor.py`](../../../../../openjiuwen/agent_teams/external/descriptor.py)、[`external/client.py`](../../../../../openjiuwen/agent_teams/external/client.py)维护。命令和协议入口由 [`skill/cli.py`](../../../../../openjiuwen/agent_teams/skill/cli.py)、[`mcp/server.py`](../../../../../openjiuwen/agent_teams/mcp/server.py)维护。工具选择细则见 [Team Tools Contract](../../../specs/agent_teams/S_08_team-tools-contract.md)，托管成员侧的工具注入见 [External Harness Member Runtime](../../../specs/agent_teams/S_27_external-harness-member-runtime.md)。

## 7. 兼容与迁移

未显式指定 `scope` 的旧连接描述仍按 `operator` 处理。F_26 中描述的成员侧 MCP inbox 和固定命令集合应按 §5.2 区分当前的 CLI 与 MCP 行为。

## 8. 验证设计与通过条件

- 描述能按默认值及显式配置解析并绑定正确会话。覆盖依据见[描述测试](../../../../../tests/unit_tests/agent_teams/external/test_descriptor.py)和[客户端测试](../../../../../tests/unit_tests/agent_teams/external/test_client.py)。
- 操作者和成员分别按作用域枚举和调用，成员模式下未选出的工具不执行，CLI 与 MCP 的 inbox 边界可分别验证。覆盖依据见 [CLI 测试](../../../../../tests/unit_tests/agent_teams/external/test_cli.py)和 [MCP 测试](../../../../../tests/unit_tests/agent_teams/external/test_mcp_server.py)。

## 9. 设计风险与已知限制

连接描述和共享数据源需要由可信宿主管理。固定 CLI 命令集与动态 MCP 工具集的可见性可能不同，外部集成应按实际前端调用。直连不负责创建或恢复被托管的成员运行时。

## 10. 按日期记录的评审与设计修订

2026-11-10 用户在本次会话确认设计正文，按当前代码已实现的范围归档。历史实施和验证记录见§11所引 F。

## 11. 参考与交接

- [F_21 外部 Agent 接入](../../../features/agent_teams/F_21_external-agent-access.md)直接记录连接描述、直连客户端、CLI 和 MCP。其中 [P2 自动拉起与侧信道注入](../../../features/agent_teams/F_21_external-agent-access.md#p2-进度形态-b自动拉起--侧信道注入)只作托管接入背景。
- [F_26 operator 与 member 作用域](../../../features/agent_teams/F_26_external-access-operator-member-scopes.md)直接记录作用域拆分及成员复用真实 TeamTools，接口细节以 §5 为准。
