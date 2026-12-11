---
title: Team 群聊设计
legacy_title: 群聊设计
author: null
author_note: 历史作者待确认；缺少原 owner 和可靠创建署名
id: D-20261107-1635-swarmchat-design
type: D
modules: [agent-teams]
legacy_modules: []
module_note: Agent Teams 群聊设计。运行入口、群消息校验、广播投递和历史同步均由 Agent Teams 提供。
files: []
slug: swarmchat-design
legacy_id: swarmchat_design
legacy_path: .agents/agent-docs/feature-designs/archive/SSD-0012-swarmchat-design/swarmchat_design.md
renamed_at: '2026-11-07T16:35:37+08:00'
id_time_basis: normalization
legacy_directory_id: SSD-0012
path_topic: swarmchat-group-chat
stage: archive
status: shipped
updated: '2026-09-30'
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: normalize-lifecycle
  previous:
    directory: archive
    missing_fields: [stage, status, created, updated, archived-date]
  basis: 本会话用户确认按 Core 已实现范围规范化为 archive/shipped；原文件已在 archive，但未声明阶段和状态。本日期仅记录本次归档状态登记，不追认首次归档、设计创建、历史审批、开发完成或验收日期。原文日期、未知作者、历史标识、锚点、F_112 归属与验证记录保留；宿主及真实端到端缺口不随归档关闭。
path_date: "2026-09-30"
path_date_note: "原稿 .agents/agent-docs/designs/archive/SSD-0012-swarmchat-design/swarmchat_design.md（Git blob 9748342fd66d120a21622823f64685edf707c276）的 最近修订。"
legacy_module_decisions:
  <未声明>:
    disposition: mapped
    targets:
    - agent-teams
    reason: 正文明确 core 群聊消息协议、Team 消息与 mentions，可关联已有 agent-teams；只补文档级关系，不改历史实现状态。
---

<a id="群聊设计"></a>

# Team 群聊设计

历史修订标记：2026-09-30。原文的“最近修订”记录当时的设计基线，原句保留于文末；它不代表本文件当前最后一次校准。2026-11-19 按 Core 已实现范围补齐固定运行时模式、工具门控及生命周期管理说明。宿主接入和真实端到端验证仍按各自证据判断，不能据归档状态推定完成。

## 职责与入口

群聊由消息自身的 `type="group_chat"` 标识，无须开启团队级群聊开关。每条公开群消息都保存为现有数据库中的一条原始广播，同步到团队 workspace 的 `history.jsonl`，再发布既有 BROADCAST 事件。

没有 mentions 时，消息仍保存和广播，但不进入专家模型上下文，也不自行推进成员的消费水位。有 mentions 时，只有被点名的专家接收近期摘录与历史文件路径。普通定向消息和普通广播沿用各自的处理规则。

core 通过现有 Runner 入口接收结构化群聊消息。首次运行使用 `run_agent_team_streaming` 的 `inputs.query`，后续输入使用 `interact_agent_team` 的 payload。两者进入相同的群聊处理函数。

普通 Team 与群聊采用独立的运行时模式。创建运行时时，首条结构化群聊输入选择 `group_chat`，普通输入选择 `team`，无输入的新运行时默认普通 Team。模式保存在 `TeamRuntimeContext.team_spec.conversation_mode`，成员启动继承模式，空输入恢复保留原模式；冷恢复也检查输入与恢复模式是否一致。已有运行时不会因后续业务消息切换模式：`interact` 遇到模式不一致时返回 `conversation_mode_mismatch`。显式 `GodViewMessage` 是内部直达 Leader 的唤醒通道，不作为外部会话模式切换；普通非空字符串仍按 Team 业务输入检查。 [运行时模式与派发](../../../../../openjiuwen/agent_teams/runtime/manager.py) · [现行群聊规约](../../../specs/agent_teams/S_28_group-conversation-and-delegation.md)。

```python
payload = {
    "type": "group_chat",
    "body": "请分析前面的讨论",
    "client_message_id": "msg-001",
    "mentions": ["expert_1"],
    "attachments": [],
}

# 已激活的团队
result = await Runner.interact_agent_team(
    payload, team_name="research", session_id="discussion-1",
)

# 首次启动或恢复时，通过现有运行接口传入同一消息结构
async for chunk in Runner.run_agent_team_streaming(
    agent_team=spec, inputs={"query": payload}, session=session,
):
    ...
```

`GroupChatMessage` 定义在 `interaction/payload.py`，并加入 `InteractPayload`。Python 调用方也可直接构造该类型作为 interact 的输入。team/session 由入口参数与运行时绑定确定；宿主输入的作者为 `user`，Agent 工具的作者由当前成员身份绑定，消息不能指定任意作者。

`mentions` 是明确的 core 成员名称列表。core 不解析正文中的 `@名字`，不把未知 mentions 回退到 Leader。不存在或已离开的成员导致请求失败；`user` 和 `passive_human` 收件人不启动模型。

`DeliverResult.ok` 表示本次消息处理成功，`data` 包含公开消息记录、是否重复、可被通知的成员列表和历史路径。`notified_members` 不代表成功送达、已读或任务完成。首条输入处理成功时，流中输出 `team.group_message.accepted`，失败时输出既有 `team.interact.failed`。

## core 模块与调用链

```text
agent_teams/
  group_chat/
    conversation.py   # history.jsonl 的同步、路径登记和清理
    handler.py        # 校验、去重、广播入库、历史同步和摘录生成
    message_handler.py # 独立群聊消费，复用通用投递生命周期
    tools.py          # group_send_message 工具和角色提示入口
  interaction/
    payload.py        # 统一输入类型、type 字段解析、DeliverResult
```

```mermaid
flowchart TD
    S[首次 run_agent_team_streaming] --> I[TeamAgent 初始输入路由]
    R[后续 interact_agent_team] --> M[TeamRuntimeManager.interact]
    I --> D[统一 dispatch_payloads]
    M --> D
    D --> G[group_chat.handler]
    A[Agent group_send_message] --> P[共享 post_message 处理]
    G --> P
    P --> DB[DB 保存一条原始广播]
    DB --> F[同步 history.jsonl]
    F --> B[发布 BROADCAST 事件]
    B --> H[事件处理与邮箱轮询]
    H --> Q[MessageDao 按消息类型、mentions 和 read_at 筛选]
    Q --> C[GroupMessageHandler 生成近期 5 条摘录和文件路径]
    C --> L[成员 Harness 接收输入]
    L --> W[成功后推进该成员 read_at]
    L -. 按需 read_file .-> F
```

群聊处理函数通过 TeamBackend 获取当前 workspace、会话和邮箱。TeamBackend 保留薄的上下文绑定与转发方法。消息模型、路径和国际化文案使用现有公共模块；配置、工具注册、会话绑定与清理在原来的接入位置调用群聊模块。

| 组件 | 职责 |
|---|---|
| `GroupChatMessage` / Runtime 输入派发 | 识别并路由结构化群聊输入 |
| `group_chat.handler` | 群消息校验、幂等入库、历史同步与摘录生成 |
| `GroupConversationLog` | 文件投影、文件锁、原子写入和清理，不保存成员水位 |
| `TeamMessageManager` | 复用既有广播事件发布和消息消费接口 |
| `MessageDao` | 广播收件人筛选、`read_at`、待启动成员与未读查询 |
| `MessageHandler` | 通用投递生命周期、Harness 接收和成功消费标记 |
| `GroupMessageHandler` | 继承通用生命周期，独立生成群聊摘录并按时间逐条消费 |
| `ExternalTeamClient` | 外部成员通过收件箱拉取相同规则筛选的消息与摘录 |

`group_chat_spec` 是 TeamBackend 内部使用的配置引用，提供语言、workspace 和首次建队所需信息，不是群聊开关。群聊没有独立的 ConversationDao 或 GroupConversationManager。

新群尚无数据库名册时，群聊输入处理复用 `build_team` 登记 Leader 和预配置成员，不把公开消息作为 Leader 的模型输入。指定专家必须已登记或来自预配置名册；群聊消息不会让模型自动创建缺失专家。

群聊复用现有广播表和成员消费水位，不给每个被 @ 的专家额外创建定向通知。广播读取根据每条消息的 `meta.type` 分类：

| 消息类型 | 收件人规则 |
|---|---|
| 普通广播 | 沿用原逻辑，发送者以外的成员接收 |
| 群聊广播 | 仅 mentions 包含当前成员时进入消费链路，允许明确 @ 自己 |
| 无 mentions 的群聊广播 | 保存、发布广播事件，但不产生模型输入 |

广播事件用于提示消费者检查数据库，不等于所有专家都要运行模型。事件回调、邮箱轮询和退出前的消息处理复用相同筛选。派发层选择独立的 `GroupMessageHandler` 处理群聊；它继承 `MessageHandler` 的通用生命周期，逐次取时间最早的一条消息，投递并标记消费后再生成下一条摘录，避免普通广播提前推进共享水位。普通 `MessageHandler` 不再自行包含群聊渲染分支。 [群聊消费策略](../../../../../openjiuwen/agent_teams/group_chat/message_handler.py)。

`GroupMessageHandler.start_mentioned_members` 在群聊广播和 Leader 邮箱轮询时查询被 @ 的 UNSTARTED/ERROR 成员，复用 `auto_start_member` 启动；Leader 自己无须被 @。普通 `MessageHandler` 不负责这项群聊扫描。查询只读取所需元数据，不读取消息正文。团队完成判定同样遵循收件人规则：未消费的 @ 消息阻止完成，无 mentions 的公开讨论不会阻止完成。

## 工具与上下文

摘录条数在群聊模块固定为 5，不暴露 `group_context_tail`；也不存在 `enable_group_chat` 配置。

Agent 使用 `group_send_message(content, client_message_id, mentions=[])` 发表公开回复，与宿主输入复用同一归档和通知逻辑。

没有独立的 `enable_group_chat` 开关，但工具受固定运行时模式和角色门控：工具工厂仅在 `conversation_mode="group_chat"` 且角色不是 `human_agent` 时装配 `group_send_message`，显式工具排除配置继续生效；工具执行时再次检查群聊模式。普通 Team 的默认工具和 policy 不含群聊能力。群聊工具与提示在装配时固定，`TeamToolRail` 不按每条输入动态增删工具，也不在模型请求前同步群聊 schema。Core 装配的外部 CLI 成员在启动时继承固定模式与群聊提示，不能把独立 `ExternalTeamClient` 能拉取摘录理解为自动具备同样的发送工具。群聊提示词复用已有语言解析逻辑，例如将 `zh` 归一化为 `cn`。 [工具装配](../../../../../openjiuwen/agent_teams/tools/tool_factory.py) · [工具执行保护](../../../../../openjiuwen/agent_teams/group_chat/tools.py) · [CLI 启动提示](../../../../../openjiuwen/agent_teams/spawn/external_cli_spawn.py)。

`spawn_passive_human` 仅向群聊 Leader 暴露，继续要求 HITT 开启且未被显式排除，执行时也检查群聊模式；普通 Team 的 `spawn_human_agent` 沿用既有规则。普通定向消息和内部广播继续使用 `send_message`，但群聊中 `send_message(to="user")` 会提示改用公开群聊工具。

每次消费 @ 消息时，从 DB 中取 `(该成员 read_at, 触发消息时间]` 内最近的 5 条公开群消息，包含触发消息。每条摘录正文最多 2,000 字符，并携带截断标记、附件数量和完整历史路径。更多内容由 Agent 使用 `read_file` 自行检索。

原生 Agent 成功接收输入后，才更新原有广播 `read_at`；投递失败时不推进该条水位。批次中存在群聊消息时按时间从早到晚处理，防止较晚的广播先推进水位、跳过前面的 @ 消息。外部 `ExternalTeamClient.fetch_inbox` 使用同样的筛选和摘录，默认成功构造收件箱条目即标记已读；`mark_read=False` 不推进水位，拉取成功不代表模型已处理。

例如专家 A 在时间 T50 被 @，成功投递后水位为 T50；在 T100 再次被 @，就从 `(T50,T100]` 取近期摘录。专家 B 有自己的水位。只内联最近 5 条也会推进整个窗口的水位，`read_at` 不代表专家逐条读完全文。

普通广播和群聊广播共用 `read_at`。混用时普通广播消费也会推进该水位，较早的群聊消息可能不再进入下次增量摘录，但全文仍保存在 `history.jsonl` 中。

## 数据库与历史文件

公开历史按 team/session 隔离：

```text
conversations/<team-scope>/<session-scope>/
  history.jsonl
```

DB 广播行的 `content` 保存原始正文，`meta` 保存 `type="group_chat"`、客户端消息 ID、发送者显示名、mentions 和附件引用。每条群消息只写一条原始广播，不按收件人复制。

`history.jsonl` 使用 JSON Lines 格式，每行一条公开群消息，正文换行编码在该行的 JSON 字符串内。每条记录包含消息 ID、team/session、客户端消息 ID、发送者及显示名、正文、mentions、附件引用、毫秒时间戳；附件不复制内容。文件只保存公开内容，成员消费水位由 DB 维护。

DB 是消息处理的依据，文件是供 Agent 阅读的历史投影。同步在文件锁内合并记录、原子替换文件；文件丢失后可从 DB 重建。当前发消息及生成摘录时都会同步历史，使用全量读取和重写，尚未实现大规模历史的增量文件同步。

格式与兼容入口见 [GroupConversation](../../../../../openjiuwen/agent_teams/group_chat/conversation.py)。已有 DB 广播在下次同步时写入 JSONL，旧 `history.json` 保留在磁盘；旧逐消息 JSON 文件须先转换为 JSONL。同步会核对 team/session，再合并消息、按时间及消息 ID 排序并原子替换文件。

同一团队、会话内的 `client_message_id` 生成稳定消息 ID，用于去重。相同内容复用已有记录；发送者、正文、mentions 或附件冲突则报错。重试会同步历史并重新发布同一广播事件，已经消费的成员通过原有水位过滤。

## jiuwenswarm 到 core

core 对宿主的接入契约如下，不要求平台使用特定的 Web 页面或会话元数据字段：

1. jiuwenswarm 根据用户交互场景识别公开群消息，将正文、稳定的 `client_message_id`、mentions 和附件引用构造成 `type="group_chat"` 的 payload。
2. 宿主完成认证、权限校验和成员名称映射，不能只把正文中的 `@昵称` 原样交给 core 期待自动识别。
3. 首条输入通过 `run_agent_team_streaming` 的 `inputs.query`，后续输入通过 `interact_agent_team`。结构化群聊 payload 直接进入统一输入派发，无须额外配置团队开关。
4. core 广播入库、同步文件并发布事件；被 @ 的专家经现有消费链路接收摘录。
5. 专家公开回复使用 `group_send_message`，继续走同一条广播链路。

无 mentions 时，宿主应以消息接收确认结束当前发送请求，不应等待 Leader 模型回复。重试必须复用原 `client_message_id`。本文说明 core 接口与宿主责任，不将该协议等同于 jiuwenswarm Web 端已经完成群聊接入。

## 设计资产生命周期与历史日期

本次仅按用户确认的 Core 已实现范围规范化为 `archive / shipped`，目录与稳定 ID 不变，不标为 `superseded`。归档不表示宿主、真实 CLI 或 Web 端到端已完成验收，也不关闭水位、事务性和历史同步规模等已知限制。

- 原 D 的 `2026-09-30` 是历史修订标记；F_112 的 `2026-09-17` 是初始实施记录日期，不能推断为 D 创建日期。
- F_112 的 `2026-10-10` 固定模式与静态装配、`2026-10-13` 被动人类工具门控记录，是后续实现演进依据；早期动态装配记录仍按历史顺序保留。
- 稳定 ID 和 `renamed_at` 中的 `2026-11-07` 是规范化登记时间，不是原设计创建或代码交付时间。
- `updated / archived-date: 2026-11-19` 仅记录本次正文校准和归档状态登记；不能解释为第一次迁入 archive 的日期、原开发完成日或审批/验收日期。
- 原作者未知说明与全部历史标识保持原值，不补 `created`、`approved-date`、验收日期或评审人。F_112 的唯一归属、历史正文及执行结果继续在原记录维护；本 D 不复制新的测试数量或补造平台验收结论。

## 生命周期与故障边界

- [F_112 群消息文件归档与成员通知](../../../features/agent_teams/F_112_group-conversation-and-delegation.md)

统一 interact 入口要求团队运行时已激活。宿主通过现有 run/恢复流程建立运行时，再投递输入；没有离线直写邮箱的独立 Runner 接口。普通成员定向输入使用现有 `OperatorMessage(body=..., target=...)`。

时间增量复用毫秒时钟，不新增序列号；同毫秒消息和时钟回拨不保证逐条消费。DB 写入、文件同步、事件发布与 Harness 接收不是同一事务：文件同步失败保留 DB 原文，重试可以修复投影；事件丢失由既有轮询读取未消费广播。进程在投递后、标记消费前退出可能导致重复投递，不承诺恰好一次。

暂停或停止团队不删除公开历史。显式删除团队或会话时，沿用数据库清理，并通过 `delete_registered` 清理相应历史和 workspace 位置登记。历史不自动过期，生产者与 Agent 需要访问同一历史文件。

## 历史正文摘录（2026-11-19 校准前）

以下逐段保留本次替换前的正文，供追溯原方案及当时的代码判断。现行规则见前文；原有评审、提交及验证记录沿用原位置。

<details>
<summary>查看替换前原文</summary>

`````markdown
群聊由消息自身的 `type="group_chat"` 标识，无须开启团队级群聊开关。每条公开群消息都保存为现有数据库中的一条原始广播，同步到团队 workspace 的 `history.json`，再发布既有 BROADCAST 事件。
`````

`````markdown
    conversation.py   # history.json 的同步、路径登记和清理
`````

`````markdown
    DB --> F[同步 history.json]
`````

`````markdown
普通广播和群聊广播共用 `read_at`。混用时普通广播消费也会推进该水位，较早的群聊消息可能不再进入下次增量摘录，但全文仍保存在 `history.json` 中。
`````

`````markdown
  history.json
`````

`````markdown
`history.json` 是包含当前会话全部公开群消息的 JSON 数组。每条记录包含消息 ID、team/session、客户端消息 ID、发送者及显示名、正文、mentions、附件引用、毫秒时间戳；附件不复制内容。文件不包含普通内部广播，也不保存消费水位。没有独立的 `.notified.json` 或逐消息 JSON 文件。
`````

`````markdown
DB 是消息处理的依据，文件是供 Agent 阅读的历史投影。同步在文件锁内合并记录、原子替换文件；文件丢失后可从 DB 重建。当前发消息及生成摘录时都会同步历史，使用全量读取和重写，尚未实现大规模历史的增量文件同步。
`````

</details>


## 本次状态规范化前原文（2026-11-19）

以下保留本次正文校准前的原句和图表片段；“最近修订”、工具注册及消费职责属于旧基线，现行说明见前文。此前 JSONL 校准摘录与 F_112 的历史验证记录保持原位。

<details>
<summary>查看本次替换前原文</summary>

`````markdown
最近修订：2026-09-30。本文描述当前 core 实现，以及 jiuwenswarm 接入 core 的消息协议；平台实际接入进度以 jiuwenswarm 代码为准。
`````

`````markdown
    handler.py        # 校验、去重、广播入库、历史同步和摘录生成
    tools.py
`````

`````markdown
    Q --> C[MessageHandler 生成近期 5 条摘录和文件路径]
`````

`````markdown
| `MessageHandler` | 将筛选后的输入交给 Harness，并在成功后标记消费 |
`````

`````markdown
广播事件用于提示消费者检查数据库，不等于所有专家都要运行模型。事件回调、邮箱轮询和退出前的消息处理复用相同筛选。MessageHandler 对群聊消息生成摘录，对普通消息使用原有渲染方式。
`````

`````markdown
Leader 的既有未读扫描查询被 @ 的 UNSTARTED/ERROR 成员，复用 `auto_start_member` 启动；查询只读取所需元数据，不读取消息正文。团队完成判定同样遵循收件人规则：未消费的 @ 消息阻止完成，无 mentions 的公开讨论不会阻止完成。
`````

`````markdown
工具不依赖团队群聊开关，但遵循角色权限：`human_agent` 当前不注册 `group_send_message`，其他适用角色可使用，显式工具排除配置仍然生效。普通定向消息和内部广播继续使用 `send_message`。群聊提示词复用已有语言解析逻辑，例如将 `zh` 归一化为 `cn`。
`````

</details>
