---
title: S_27 External Harness Member Runtime
author: alan_cheng
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: S_27_external-harness-member-runtime
type: S
modules:
- openjiuwen/agent_teams
files: []
author_email: chengshuo5@huawei.com
---

# S_27 External Harness Member Runtime

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/agent_teams/external/member_runtime.py`、`openjiuwen/agent_teams/external/cli_agent/spawn.py`、`openjiuwen/agent_teams/spawn/external_cli_spawn.py` |
| 最近一次修订日期 | 2026-12-03 |
| 关联 feature | F_95_dsh-external-harness-adapter.md、F_96_protocol-harness-providers-and-member-migration.md、F_113_external-harness-builtin-model-selection.md、F_114_swarmflow-thirdparty-agent.md、F_115_external-session-fork.md、F_116_swarmflow-thirdparty-model-source.md、F_117_third-party-harness-provider-members.md、harness F_08_provider-owned-model-config.md、harness F_09_auth-fallback-as-a-protocol-capability.md、F_125_team-expert-catalog-and-spawn.md、F_20261110_1851_leader-external-harness.md、F_20261123_1059_external-member-execution-environment.md |

## 范围 / 边界

本规约定义由宿主拥有生命周期的三方 Harness（`openjiuwen.harness_protocol.HarnessProtocol` 实现）
如何成为团队成员：`ExternalHarnessMemberRuntime` 的契约、它对 `harness_providers.HarnessIOAdapter`
的依赖、`build_cli_runtime` 对 claude / codex 与三方 provider 的分派，以及 `external_cli_spawn` 的绑定顺序。
同一个 runtime 也可以驱动 Leader（`LeaderSpec.cli_agent`，见不变量 16–18）：Leader 与 teammate 的差别只在
runtime 何时构建、session 相关的绑定何时发生。

不在范围内：协议本身（`openjiuwen/harness_protocol`）、provider 实现（`openjiuwen/harness_providers`，
见 harness `S_19`）、adapter 型子进程 CLI（`CliRuntimeBase`，见 F_22 / F_25）、
`ExternalTeamClient` 直连接入面（F_21 / F_26）。

## 不变量

1. **只消费一次 `events()`**。member runtime 通过 `HarnessIOAdapter` 持有唯一的 continuous
   consumer；宿主永远不直接读取 harness 事件流，也不并发使用 `turn_events()`。
2. **投影在 adapter，团队语义在 runtime**。`OutputSchema` chunk 的形状（`llm_output` /
   `llm_reasoning` / `tool_call` / `tool_result` / `__interaction__`）由 `HarnessIOAdapter` 决定；
   member runtime 不复制投影逻辑，只叠加 team session、可靠性、观测、fallback 持久化与 MCP 挂载。
   provider 的 `IDLE` 保留轨迹窗口。Stop 沿用既有收尾流程，注销事件订阅、关闭 recorder、执行 teardown hook 并结束成员会话。
   确认 provider 已停止、事件泵退出且 recorder 收尾完成后，runtime 按原执行令牌释放窗口。Stop 抛错或取消且生产者退出尚未确认时保留窗口，后续 Stop 或 Dispose 重试未完成的停止步骤。
   同一主体重建后从新 epoch 的基线继续。历史消息的来源标记随原有轨迹记录保存。
3. **宿主服务在 start 时注入**。`_host_context` 用 `dataclasses.replace` 把成员 child AgentSession 的
   checkpoint / checkpoint sink、`bind_mcp_servers` 的 MCP、`bind_tools` 的 Native Tools、adapter 的
   interaction handler 与相应 `HostCapability` 合并进 provider `HarnessContext`；context factory 只描述
   provider-neutral 字段，不作为团队 Native Tools 的第二注入入口。
4. **checkpoint 落在成员自己的 AgentSession**。sink 写 `external_runtime = {backend: <card.name>,
   checkpoint: <envelope>}`；`resume_external_backend=True` 时必须读到同 backend 的 checkpoint，否则
   `HarnessStateError`，且以 `ResumePolicy.REQUIRE_RESUME` 启动；有 checkpoint 但非严格模式时用
   `RESUME_IF_AVAILABLE`。
   `require_checkpoint=True`（默认 `False`）与 `resume_external_backend` 联用：指针缺失时 `start()` 抛
   `HarnessProtocolError` 而非告警后新开会话——供已知成员有历史的宿主（swarmflow 冷续跑）使用；团队对话
   场景保持默认。`build_cli_workflow_runtime()`（`external/cli_agent/spawn.py`）是 `build_cli_runtime()` 的
   工作流兄弟：`HarnessContext` 直构、无 `OPENJIUWEN_TEAM_JOIN`、`inject_mcp=False`、无团队系统提示词，
   启动件取自 `ExternalCliAgentSpec` 条目（`F_114`）。
`seed_checkpoint=<provider data>` 在首次 `start()` 前把宿主产生的指针写成该成员自己的 checkpoint 信封
（`agent_id` / `host_session_id` 取自 context），供 fork 子会话以 `require_checkpoint` 续接；只在首启消费一次。
`HarnessCard.fork_modes` 声明 provider 可原生物化的分支模式（`F_115`）。
工作流成员在发射前经 `plan_external_model` 校验并解析三参数（`model` / `builtin_model` / `effort`，
`build_cli_workflow_runtime(model_config=...)` 接收结果），命中 pool → 端点配置、命中目录 → CLI 自身登录、
违反规则非重试失败、**绝不回退**（`F_116`）。
5. **可靠性只由结构化事件驱动**。`TurnLifecycleEvent(STARTED)` → `begin_attempt(phase="turn")`；
   `FAILED` → 用 `TurnResult.error`（`category` / `code` / `provider_data.sdk_error_type` /
   `http_status`）`finalize_failure` 一次；`DiagnosticEvent(data.kind == "retrying")` →
   `publish_retrying`；`start` 抛出的 `ProviderStartupError.error` → `finalize_failure` +
   `mark_member_error`。runtime 不解析 SDK 异常文本。
6. **`immediate=True` 是能力感知的**。IDLE 时为 AUTO；RUNNING 且 provider 声明 STEER 时为 STEER，
   否则 FOLLOW_UP；STEER 与 terminal 竞争失败且 provider 已 IDLE 时重试 AUTO。abort 同理：优先声明的
   模式，其次另一种，最后按 `stop_on_unsupported_force_abort` 停止整个 cycle 或抛
   `UnsupportedHarnessCapabilityError`。
7. **团队上下文搭车语义不变**。`send` 在投递前把 `TeamContextTracker.pending_text` 拼到正文最前，
   投递成功后才 `commit`；`announce_team_context` 单独投递；`InteractiveInput` 不搭车。
8. **轨迹观测只消费协议事件**。runtime 不接任何厂商观测通道；`bind_trajectory_recorder` 绑定
   `HarnessTrajectoryRecorder` 后，`_host_context` 声明 `HostCapability.MODEL_REQUEST_OBSERVATION`，
   每个 envelope 原样交给 recorder，`TurnLifecycleEvent(STARTED)` 前先经 `resolve_member_turn` 开成员
   turn 并 `record_turn_identity`，`send` 时 `record_input`，`stop` 时 `close`。recorder 异常只记
   debug 日志，不影响成员。Claude `transport_factory` 仍只在 `build_cli_runtime` 构造 harness 时注入。
   见 [[F_112_harness-protocol-trajectory-observation]]。
9. **legacy 回调名保留**。`harness.state`（`old` / `new` / `session_id`）与 `harness.round`
   （`kind` / `round_id` = 协议 `turn_id` / `result` = `TurnResult | None`）是 `StreamController`
   的兼容契约；不得反向把 `round` 写进公共协议。
10. **认证 fallback 先持久化再生效**。runtime 把自己作为 adapter 的 `provider_interaction_handler`
    注入（因此 context 总是带 `HostCapability.PROVIDER_INTERACTION`），只应答
    `request_type == "auth_fallback"`：`bind_fallback_promotion` 绑定的 `promote()` 返回 `True` →
    `COMPLETED`，返回 `False` 或抛异常 → `DECLINED`（provider 随即回退原生端点）；未绑定 promotion
    时直接 `COMPLETED`；其它 request type 一律 `DECLINED`。`ProviderEvent("auth_fallback_activated")`
    只作日志观测，不再触发持久化。认证 fallback 只挂给**原生端点**成员（`ExternalCliModelConfig`
    的 `api_base` 与 `provider` 都为空：未配模型，或选了内置模型）；已在端点上的成员不挂。能否挂由
    `backends.takes_auth_fallback(cli_agent)` 判定：按 backend 的 `provider`（claude → claudecode、codex →
    codex、三方即自身）解析 provider，要求它实现 `ModelConfigProvider` 且 card 同时声明 `AUTH_FALLBACK` 与
    `ENDPOINT_MODELS`（回退是池里的端点模型），adapter 恒假（harness
    [[F_09_auth-fallback-as-a-protocol-capability]]）；不按 CLI 名字写死。三方成员同样绑定 `bind_fallback_promotion`。
11. **内置模型先落库、再推活成员**（[[F_113_external-harness-builtin-model-selection]]）。
    `TeamMember.options.builtin_model` 是单一事实来源：`build_context_from_db` 把它放进
    `TeamRuntimeContext.builtin_model`，`external_cli_spawn` 按 **内置模型 > pool 分配 > 静态
    `model_config`** 取成员模型。运行中切换只经 `set_model_selection` → `HarnessModelControl.set_model`，
    正在跑的 turn 不换模型，下一个 turn 前生效；harness 未运行时返回 `False`，由下次启动读 options 生效。
    认证 fallback 被持久化（`promote_member_fallback_model`）时同时清掉 `builtin_model`。
12. **团队工具按 provider 的进程内通道注入**。Claude 通过 SDK in-process MCP server 注册工具；
    Codex 仅通过 `bind_tools` 延迟绑定 `ExternalTeamToolGateway`，runtime 启动时写入
    `HarnessContext.tools`，在
    `thread/start.dynamicTools` 注册顶层 function tools，并通过 `item/tool/call` server request
    回调执行。两条通道都在成员 `configure` 后基于真实 `TeamBackend` 调用
    `create_team_tools`，不经过 `ExternalTeamClient`、外部消息传输或 Gateway WebSocket。
    Codex gateway 固化父团队 session id，每次 `invoke` 用 `set_session_id` /
    `reset_session_id` 临时绑定；首次启动和 checkpoint 恢复都由 spawn 路径重新构造 gateway，
    因而动态表与消息 topic 始终使用当前父团队 session。
13. **三方 provider 成员只拿通用配置与 stdio 团队工具**（[[F_117_third-party-harness-provider-members]]）。
    `backend_for` 的查找顺序是 SDK backend → 子进程适配器 → 三方 provider（`available_providers()`
    中不属于内置 `PROVIDER_NAMES` 的名字），同名时前者永远优先。三方成员的 harness 由
    `resolve_provider(name).create(config)` 建出，`config` 只含 `cwd` / `env` / `inherit_process_env` /
    `skills` / `skill_conflict`，以及团队配置了的 `cli_path` / `system_prompt_mode`。card 声明
    `MCP_TOOLS` 时绑定 `mcp_server_command` 的 `McpServerConfig(STDIO)`（env 仅 `MCP_SERVER_ENV_VARS`），
    否则成员没有团队工具。认证 fallback 只交给声明 `AUTH_FALLBACK` 的三方 provider（spawn 的
    `_negotiate_provider_fallback` 丢弃其余并记日志）；`command_override` / `codex_bin` /
    `ssh_transport` / claude、codex 专属参数直接拒绝。
14. **成员模型一律经 provider 的 `model_config` 映射**（harness [[F_08_provider-owned-model-config]]）。
    团队把内置模型（`builtin_model`）、池分配与静态 `model_config` 都转成 `ModelChoice`
    （`cli_agent.spawn.model_choice`：无 `api_base` / `provider` 即内置），连同仅在内置模型上挂的认证
    fallback 交给 `harness_providers.factory.provider_model_config`，并入 provider 配置；claude / codex /
    三方没有分支，不能跑的选择即 `AGENT_TEAM_CONFIG_INVALID`。端点模型只交给声明 `ENDPOINT_MODELS`
    的三方 provider（`backends.provider_takes_endpoint_models`）：未声明时 spawn 丢弃并记日志，
    `_provider_filter_for_cli` 也不向 leader 列出池里的模型。运行中切换仍走 `set_model_selection`。
    `external_cli.fallback_model_name`（`spawn_teammate` / `spawn_expert` / 内联成员的同名对象）可选：省略 / `null` / 空白都是"不回退"；只有能回退的 CLI 才在
    存在兼容模型时被要求填写、才出现在 `compatible_fallback_models` 目录里，其余 CLI 给出模型名即报错并提示省略。
15. **成员启动配置的来源有三层**（`_external_cli_config_for_member`，F_125）：预定义外部成员自己的
    `external_cli` → 成员行持久化的配置（`spawn_expert` 与调度模式 `create_task` 的外部专家内联成员写入
    `options.agent_template.external_cli`，经
    `TeamRuntimeContext.template_external_cli` 传入）→ `TeamAgentSpec.external_cli_agents` 中同类型的声明。
    `spawn_expert` 写入的是 `merge_external_cli_config(声明配置, 模板配置)`：以声明的宿主级配置为底，叠加模板
    的技能（追加在声明技能之后）、`skill_conflict` 与非默认的 `runtime.config` 键；三条外部 CLI 登记路径
    （`spawn_teammate` 带 `cli_agent`、`spawn_expert`、内联成员）共用 `tool_member.register_external_cli_member`（声明检查 +
    模型规则 + 登记），CLI 类型未声明时不登记。
16. **Leader 的 runtime 构建期不碰 session**。`LeaderSpec.cli_agent` 按名引用 `external_cli_agents`，
    `TeamAgentSpec.build()` 把它写进 leader 的 `TeamRuntimeContext.cli_agent`；`AgentConfigurator.setup_agent`
    据此调用同步的 `build_external_leader_runtime`（`spawn/external_leader.py`）。start context 是
    `ContextFactory`，CLI 进程不注入 `OPENJIUWEN_TEAM_JOIN`。session 相关的三件事——系统提示词与
    `host_session_id`、leader 团队工具集、轨迹 recorder——都在每次 `start(team_session)` 时由 startup hook
    与 context factory 以当前 session 重建；runtime 在每个 run cycle 结束时被 `finalize_round` 停掉，下个
    cycle 经 Leader 自己的 child AgentSession checkpoint 续接 provider 会话。
17. **Leader 只能跑在 SDK backend 上，且工具集由 leader 自己的 `TeamBackend` 构造**。leader 工具依赖该
    backend 上的回调（成员拉起、模型分配、`on_team_built`），stdio MCP 只有最小 backend 接不住，所以
    `leader.cli_agent` 的 `backend_for(...).kind` 必须是 `sdk`（claude / codex），由 spec 校验保证。工具集与
    leader 提示词按同一组模式轴解析（`dispatch_mode` / `team_mode` / `bootstrap_mode` / `lifecycle` /
    `teammate_mode`），并排除要对本地 DeepAgent 对话做快照的 `checkpoint`。`enable_fork` 可与
    `leader.cli_agent` 同开：Leader 保留 `list_checkpoints`，fork 来源只能是进程内原生队友，
    `TeamBackend.leader_forkable()` 为 False，`spawn_teammate` / `spawn_expert` 在登记成员前拒绝省略
    `fork_source` 或以 Leader 为来源的 fork。Leader 不绑定可靠性上下文与认证 fallback 持久化；
    它没有上级可报，所以构建时打开 `surface_turn_failures`：FAILED turn 由
    `HarnessIOAdapter(emit_turn_failure=True)` 投影成 DeepAgent 的 `task_failed` 帧进入 Leader 的输出流；
    FINISHED turn 由 `emit_turn_answer=True` 把最后一次工具调用之后的回复段（整轮未流出任何回复文字时才用 `final_output`）投影成 DeepAgent 回合收尾的 `answer` 块，
    宿主据此提交 Leader 的回复（与原生 Leader 同一契约）。启动时的 `REFRESH_TEAM_CONTEXT` 不向 Leader 单独公告，
    待发团队上下文随唤醒它的那条输入一起投递。
    teammate 默认关闭，失败仍走 leader 邮箱。
    **swarmflow 由 `ExternalSwarmflowHost` 托管**：`enable_swarmflow` 的团队里，`setup_agent` 的外部分支照常
    构建团队级 `SwarmflowInfra`，`bind_external_leader` 建一个宿主并跨 run cycle 复用（后台 run 比启动它的
    周期活得久），startup hook 每次只把 Runner 挂接的 session 级控制器刷进宿主；此时工具集含 `swarmflow` 与
    `async_tasks_list` / `async_task_output` / `async_task_cancel`，bootstrap 提示词带协作机制选择。没有宿主
    （未启用 swarmflow）时三个 `async_task*` 工具被排除。为此 `ExternalHarnessMemberRuntime` 保存
    `set_background_task_controller` 传入的控制器（只有 Leader 会被传入），`dispose` 先经它
    `stop_by_owner(<成员名>, include_paused=True)` 再停 provider。宿主的 `build_context` 永不为空：团队没有
    平台 build context 时用普通 `BuildContext` 兜底，三方 worker 白名单与专家表才有处可挂（对外部 teammate
    的宿主同样成立）。
18. **"历史已恢复"只在 provider 会话真的续上时成立**。Leader 的 startup hook 在 member session 打开后
    检查 `has_stored_checkpoint()`：没有本 backend 的 checkpoint 就 `clear_history_restored()`，使
    `build_team` 仍可调用以重新披露协同准则；有 checkpoint 时系统提示词用 `leader_bootstrap_recovered`
    变体。协同准则的披露时机与原生 Leader 相同：`bootstrap_mode="leader"` 经 `build_team` 返回值，
    `"framework"` 经 `TeamContextTracker(policy_text=...)` 的 `<team-policy>` 块。
19. **`pause` 对不能暂停的 provider 降级为 graceful abort**。provider 未声明 `PAUSE_RESUME` 但声明了任一
    abort 能力时，`pause()` 在 RUNNING 状态下执行 `abort(immediate=False)`：会话历史留在 provider 侧，
    状态落 IDLE，不产生 `pending_resume`，被暂停的轮次不会自动续跑。既不能暂停也不能中止的 provider 仍抛
    `UnsupportedHarnessCapabilityError`。对 Leader 与 teammate 同样生效。
20. **成员执行环境在每次 `start` 时并入 provider 进程环境**（[[F_20261123_1059_external-member-execution-environment]]）。
    `AgentConfigurator` 采纳外部 runtime 时，若 `spec.build_context` 非空，按原生成员同样的方式派生成员
    BuildContext（成员名 / 角色 / 语言 / card id，extras 独立且注入成员 `TeamBackend`），把它的
    `resolve_execution_environment` 经 `bind_execution_environment` 交给 runtime。runtime 在解析 start
    context 之后、调用 provider 之前取一次快照，按 `ExecutionEnvironment.merge(context.env)` 合并（values
    < context.env < overrides）写回 `HarnessContext.env`。provider 进程环境在启动时固定，策略变化从下一次
    `start` 起生效，不会像原生成员那样逐次工具调用生效；值为 null 的删除项无法表达为 provider env，
    会被丢弃并告警。resolver 抛错时 provider 不启动、成员 session 收尾，与原生工具调用一致地 fail closed。
    没有平台 build context 时不绑定，provider env 不变。Leader 与 teammate 同样生效；swarmflow workflow
    成员（`build_cli_workflow_runtime`）与适配器型 `CliRuntimeBase` backend 不在此范围。

## 接口契约

```python
class ExternalHarnessMemberRuntime:
    def __init__(self, *, harness: HarnessProtocol, context: HarnessContext | ContextFactory,
                 team_context_tracker=None, stop_on_unsupported_force_abort=False,
                 resume_external_backend=False, agent_kind: str | None = None,
                 inject_mcp=False, mcp_server_name="openjiuwen-team") -> None
    # pre-start bindings
    def bind_team_context_tracker(tracker) / bind_mcp_servers(servers) / bind_tools(tools) / bind_trajectory_recorder(recorder)
    def bind_fallback_promotion(promote)   # promote: () -> Awaitable[bool]; answers the auth_fallback interaction
    def add_teardown_hook(hook)
    def add_startup_hook(hook)             # hook(team_session): runs on every start, after the member
                                           # session is open (agent id known at construction), before
                                           # the start context is resolved
    def bind_execution_environment(resolver)  # resolver: () -> Awaitable[ExecutionEnvironment] | None;
                                              # merged into the start context env on every start
    def reset_tool_bindings()              # drop MCP servers / native tools bound for the next start
    def has_stored_checkpoint() -> bool    # the open member session holds this backend's checkpoint
    def bind_reliability_context(*, session_id, team_backend, leader_name, update_status_cb, messager)
    # MemberRuntime surface
    async start(*, team_session=None) / stop() / dispose(); state; session_id; outputs()
    async send(content, *, immediate=False) -> SendReceipt | None
    async announce_team_context() / abort(*, immediate=False) / pause() / resume(*, query=None)
    async set_model_selection(selection: ModelSelection) -> bool   # False: harness not running
                                                                   # raises if the card lacks MODEL_SELECTION
    async subscribe(*, on_state=None, on_round=None)
    has_pending_interrupt() / is_pending_interrupt_resume_valid(user_input)
    # read-only
    provider_name; reliability_agent_kind; trajectory_recorder; inject_mcp; mcp_server_name
```

`build_cli_runtime(ctx, ...)` 对 `ctx.cli_agent == "claude" | "codex"` 返回
`ExternalHarnessMemberRuntime`（provider 分别为 `ClaudeCodeHarness` / `CodexHarness`），对三方 provider
名字同样返回 `ExternalHarnessMemberRuntime`（harness 由 `resolve_provider` 建出，`agent_kind` 为 provider
名字），适配器 backend 返回 `CliRuntimeBase` 子类；返回类型别名 `MemberRuntimeLike`。claude 分支保留
`ExternalCliAgentSpec` 的 `cli_path` / `add_dirs` / `ssh_transport` / 模型与 fallback 语义，codex
分支保留 `codex_bin` / `bypass_approvals_and_sandbox` / `turn_idle_*` / `mcp_default_tools_approval_mode`
并在成员 `configure` 后把本地团队工具作为 `ExternalTeamToolGateway` 注入。

`external_cli_spawn` 的绑定顺序：`configure` → `bind_team_context_tracker` →
`_bind_protocol_member_team_tools`（claude-code 绑定 in-process MCP；codex 绑定 Dynamic Tools）→
`bind_reliability_context`
→ `Runner.run_agent_team(member=True)`；`finally` 调 `runtime.stop()`。

## 数据结构

| 项 | 位置 | 说明 |
|---|---|---|
| `external_runtime` state | 成员 child AgentSession | `{backend, checkpoint}`；`checkpoint` 是 `HarnessCheckpoint` 的 JSON 信封（`checkpoint_to_dict` / `checkpoint_from_dict`） |
| `_extra_mcp_servers` | runtime 内存 | start 前绑定的 `McpServerConfig` 列表，start 时并入 context |
| `builtin_model` | `TeamMember.options` | `{model, effort}`：成员在 CLI 自身登录上跑的内置模型；spawn / `set_member_model` 写入，fallback 提升时清除 |
| `_bound_tools` | runtime 内存 | 成员 configure 后绑定的本地 `ToolGateway`，start 时并入 context |
| `_round_seq` / `_current_round_id` | runtime 内存 | 可靠性 `round_id`（单调整数），与协议 `turn_id` 并存 |

## 与其它 spec 的关系

- `S_18_harness-interaction-contract.md`：`MemberRuntime` 表面；本 runtime 是其外部 harness 实现。
- `S_19_reliability-framework.md`：`RuntimeReliabilityContext` 的 delivery 语义；本规约只定义事件到
  该上下文的映射。
- harness `S_19_harness-providers.md`：provider 骨架、IO adapter 与 factory 的契约。
