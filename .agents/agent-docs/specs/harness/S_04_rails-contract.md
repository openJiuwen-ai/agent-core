---
title: S_04 Rails 契约
author: yangzequ
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: S_04_rails-contract
type: S
modules:
- openjiuwen/harness
files: []
author_email: yangzequ1@huawei.com
---

# S_04 Rails 契约

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/harness/rails/` |
| 最近一次修订日期 | 2026-12-28 |
| 关联 feature | `F_01_ask-user-otel-events.md`、`F_02_genai-semconv-tool-spans.md`、`F_21_cua-desktop-subagent.md`、`F_22_cli-jiuwen-memory-rail-mount-and-switch.md`、`F_20261124_1707_checkpoint-step-resume-develop.md` |

## 范围 / 边界

`TTSERail.begin_close()` 停止新归纳和 dream 调度。宿主在反注册前调用
`await rail.aclose(timeout=10, grace_timeout=5)`，以总等待预算与宽限预算收尾已有任务及目录附件。
线程写入不能用取消 awaiter 证明停止，因此超时抛出 `TimeoutError` 并保留任务引用；
宿主保持 closing、依赖和写权，重试关闭，不允许新 owner 接管。成功关闭后再执行同步 uninit。
此约束仅属于 TTSE，不为其他 Rail 增加通用的异步关闭义务。

本规约定义 `DeepAgent` 的 rail（行为约束层）的**跨子模块契约**：三层基类、
事件命名空间路由、priority 梯队、挂载生命周期、两套平行拦截体系、rail 的编写清单。
`rails/AGENTS.md` 是子模块本地规则（含每个坑的展开），本 spec 是它的**规约版**——
跨子模块引用 `DeepAgent` / `core` 的边界在此钉死。

具体覆盖：

- 三层 rail 基类：`AgentRail`（core）→ `DeepAgentRail` → `BaseInterruptRail` /
  `BaseSecurityRail`。
- 事件双命名空间路由：`_BRIDGE_EVENTS` / `_OUTER_ONLY_EVENTS` / `_DEEP_EVENTS`
  （在 `deep_agent.py` 的 `_register_rail_selective`）。
- priority 梯队与注册动线（init 顺序 + 回调链顺序由一个数决定）。
- 挂载生命周期：`init` 由 core `init_rail` 调用，`uninit` 撤销；rail 按对象身份管理。
- 两套平行拦截体系（`BaseInterruptRail` vs `BaseSecurityRail`）与决策类型。
- `rails/__init__.py` 的公开导出面（`__all__`）。

不在本规约范围内：
- 具体 rail 的内部实现 —— 见各 rail 的 docstring 与 `rails/AGENTS.md`。
- 事件枚举 `AgentCallbackEvent` / `EVENT_METHOD_MAP` 本身 —— 在
  `openjiuwen/core/single_agent/rail/base.py`（core 规约管辖）。
- 安全引擎的 permission 求值（`security/`）—— 见 `S_08`。

## 不变量

1. **三层基类不变**：`AgentRail`（core）是根；`DeepAgentRail` 增加
   `before_task_iteration` / `after_task_iteration` 两个外层 task-loop 钩子 +
   `set_workspace` / `set_sys_operation` 注入；`BaseInterruptRail` 只拦
   `before_tool_call`；`BaseSecurityRail` 按 `supported_events` 声明任意事件。
2. **新增 `AgentCallbackEvent` 成员必须三选一放入一个集合**：`_BRIDGE_EVENTS`（内层
   ReActAgent）、`_OUTER_ONLY_EVENTS` / `_DEEP_EVENTS`（外层 DeepAgent）。漏放不报错——
   兜底注册到外层并打 `logger.warning`；若事件实际由内层 `ctx.fire`，rail 回调**一次都不会跑**
   （命名空间 key 是 `f"{event_namespace}_{event}"`，每个 agent 实例一份 `_instance_id`）。
   `tests/unit_tests/harness/test_deep_agent_rail_event_routing.py` 强制三个集合完全覆盖
   `set(AgentCallbackEvent)` 且互不相交。
3. **priority 数值越大越先**；排序稳定，同 priority 保持注册顺序。`register_callback`
   默认 priority 是 **100**。同一个数决定 init 顺序和回调链顺序。唯一的例外入口是
   `AgentRail.callback_priority(event)`：默认返回 `priority`，rail 可只为某一个 hook 换位置
   而不改变 init 顺序。当前仅 `EvolutionRail` 用它：其 `after_tool_call` 以
   `priority - 1_000_000` 注册，排在该链所有回调之后——它读取的 tool span 由观测 rail（10）
   在同一链中结束，且记录的是其它回调可能改写后的结果。
4. **priority 梯队是契约**（当前梯队，改它必须先 grep 是否有别的 rail 在注释里点名）：
   `100 SysOperationRail` → `95 McpRail / SkillUseRail / SubagentRail` →
   `90 TaskPlanningRail / ProgressiveToolRail / BaseInterruptRail / PermissionInterruptRail /
   BaseSecurityRail / VerificationRail` → `85 AgentModeRail / SafetyPromptRail /
   ContextAssembleRail / Context*ProcessorRail / MultimodalContextSummarizerRail / Skill*CreateRail` →
   `80 MemoryRail / CodingMemoryRail / HeartbeatRail / Skill*EvolutionRail` →
   `75 ExternalMemoryRail / JiuwenMemoryRail / JiuwenMemoryCodingRail`（外接记忆 rail，在 MemoryRail(80) 之后、
   LLMRetry(70) 之前） →
   `70 LLMRetryRail / ToolCallResilienceRail` → `60 EvolutionRail / LspRail` →
   `50 core 默认`（含 `tools/cua/rails.py` 的 Cua*Rail） → `10 TrajectoryRail / TaskCompletionRail`。
5. **`init` 从不被回调框架调用**，只由 core 模块级 `init_rail(rail, agent)` 调用（>0.1s 升
   INFO）。三个调用点全在 `deep_agent.py`：`_ensure_initialized`（主路径，按 priority 降序）、
   `register_rail`（运行时单个挂载）、`start()`（仅对 `TaskCompletionRail` 二次 init，
   **写 rail 必须幂等**）。
6. **rail 是有状态的长生命周期实例，按对象身份管理**：`_pending_rails` / `_registered_rails` /
   `_stale_rails` 三列表 + `_hot_reload_rails` 按类型局部替换。需要跨重建存活的状态，
   注入复用对象、由每轮新建的 rail 包装。
7. **`uninit` 必须撤干净**：移工具前先校验 card 身份——`ability_manager.get(name) is card`
   才算自己加的（`MemoryRail` / `ProgressiveToolRail` 为标准姿势）。
8. **两套拦截体系互不混用**：
   - `BaseInterruptRail`：只挂 `before_tool_call`；子类实现 `resolve_interrupt(...) ->
     InterruptDecision`；决策 `approve` / `reject` / `interrupt`。
     `user_input is None` = 首次进入，非 None = 中断 resume 回来。
   - `BaseSecurityRail`：`supported_events` 声明的任意事件；**完全覆写 `get_callbacks()`**
     只按 `supported_events` 生成；决策 `SecurityAllow` / `Reject` / `Interrupt` / `Alert`。
     忘声明 `supported_events` → 一个回调都不注册；`SecurityInterrupt` 在 model 事件上
     被**静默降级成 Reject**（带 WARNING），只有 tool 事件才真中断。
9. **自定义 `__init__` 必须调 `super().__init__()`**——`DeepAgentRail.__init__` 是唯一给
   `self.sys_operation` / `self.workspace` 赋初值的地方。
10. **`DeepAgentRail` 子类必然多注册两个 no-op 回调**（`_is_base_method` 拿
    `self.__class__.<m>` 与 `AgentRail.<m>` 比）；功能无害，排查回调链时可见。
11. **ask_user 跨中断不持有 Span**：首次中断前在当前短生命周期 Span 写入
    `ask_user.requested` OTel event，恢复并得到终态答案后在新 Span 写入
    `ask_user.resolved`；两个 Span 均走既有生命周期正常闭合。两条事件以
    `session_id + execution_subject_id + interaction_id` 关联，前端不得从 LLM 输出或下一次
    请求反推 ask_user 生命周期。
12. **工具包装层必须保持中断透明**：`ToolInterruptException` 是交互控制流，不是工具失败；
    deferred 工具经 `tool_search` / `tool_call` 执行时，`ProgressiveToolRail`、包装工具和
    `AbilityManager` 必须将其原样传回既有中断处理路径，不得包装进 `ToolOutput` 或转换成
    `AbilityExecutionError`。若 target 工具在包装层内中断，中断请求保留 target call ID，
    但恢复执行必须从原 outer wrapper tool call 重新进入，以保持授权链和模型上下文中的
    tool-call ID 配对；不得把 target 当作新的 deferred 工具直调，也不得放宽普通直调限制。

12. **观测 rail 不定义第二套 GenAI 字段**：工具 span 只写共享 semconv 中的
    `gen_ai.tool.call.id/arguments/result` 与 `gen_ai.tool.name`，资源标识放入
    `openjiuwen.tool.resource_id`。Evolution rail 只清洗这套标准字段；历史输入兼容属于
    trajectory 读取边界，不属于 rail producer。
13. **多模态截图归档 rail 是共享实现**：`rails/multimodal_context_summarizer_rail.py` 的
    `MultimodalContextSummarizerRail(screenshots_to_keep=3, *, protected_user_message_names=(), tool_images_only=False)`
    在 `before_model_call` 中把较早的带 `image_url` 的 user 消息图像替换为
    `ARCHIVED_SCREEN_PLACEHOLDER` 文本，保留最近 `screenshots_to_keep` 条；`name` 在
    `protected_user_message_names` 中的消息不参与计数也不被替换；`tool_images_only=True` 时只计数并归档
    ReActAgent 为工具结果图片追加的 user 消息（按元数据 source kind `tool_result_images` 识别，
    不看说明文字），用户自己发送的图片不被归档。cua_agent 始终使用它；
    browser_agent 在调用方未传入同类 rail 时注入 `tool_images_only=True` 的默认实例（`S_18`）；`tools/mobile_gui/rails/multimodal_context_summarizer_rail.py` 保留原导入路径，
    是预置 mobile 受保护消息名的子类。
14. **中断带 id、类型和发起者，答复只给发起它的 rail**：
    - 每个中断请求有 `interrupt_id`（中断处理器收集暂停的调用时分配，`after_tool_call` 里还没有；
      同一调用上的后一次中断得到新 id，只因同一 rail 的上一个中断未被回答而再次发起的中断沿用
      原 id，即使问题变了）、`interrupt_kind`（`InterruptKind`，空串 = 未声明；只供宿主渲染和决定答复形状）和
      `interrupt_owner`（发起它的 rail 的键）。暂停结果里每个 `ToolCallInterruptRequest` 都带这三项
      和 `tool_call_id`。
    - **答复按发起者路由，不按类型**：rail 在 `_raise_interrupt` / `_raise_tool_interrupt` 中调
      `stamp_interrupt` 写入 owner（默认类路径，可按实例设置）和 kind（请求未自带时），
      `after_tool_call` 里已可见；id 只由中断处理器分配。恢复时
      `_get_user_input` 只返回本 rail 发起的中断的答复，没有则为 `None`（= 首次进入）。答复按
      （调用, owner）存放，所以一个 rail 在一个调用上同时只有一个待答的中断；**同一 agent 上挂两个
      同类 rail 时，必须给其中一个设置不同的 `interrupt_owner`**（框架不检查）。
    - **agent 内部只按 `interrupt_id` 认答复**：宿主用 `InteractiveInput.answer(interrupt_id, value)`。
      `update(tool_call_id, value)`、纯文本与 dict 只在恢复开始时换算一次：`update` 给该调用当前等待
      的中断；键含暂停调用 id 的 dict 只回答这些调用；其他输入（纯文本标记为 `unaddressed`）给每个
      调用当前等待的中断。原始恢复输入仍放在 `RESUME_USER_INPUT_KEY`（或请求
      `metadata["resume_user_input_key"]` 指定的键）下，供宿主自己的 rail 读取。
    - 升级前持久化的中断没有 id：加载时按调用 id 生成 `intr_<tool_call_id>`，按调用 id 的答复照常
      换算到它；其发起者未知，对应 rail 会再问一次。
    - 同一调用仍暂停时（包括之后在子 agent 内暂停的调用），之前轮次的答复带到后续轮次
      （`carried=True`），被同一 rail 再次询问的答复丢弃。有外部副作用的 rail 用
      `is_carried_answer(ctx.extra, tool_call_id)` 避免重复：权限 rail 对携带的批准不再写规则，
      `permission_scene_hook` 的入参带 `answer_carried`。权限 rail 收到的每个批准（新的或携带的）都
      重新做引擎判定，等待期间新增的 deny 规则生效。
    - **暂停不是异常**：rail 中断与客户端工具暂停在 `@rail` 包装层不触发 `on_tool_exception`、不重试；
      `after_tool_call` 仍触发，此时 `ctx.is_paused` 为真、调用还没有结果。客户端工具调用的事件顺序：
      `before_tool_call` 一次（暂停时）、`after_tool_call`（`is_paused`）、收到答复后再一次
      `after_tool_call`（带结果）；答复后的调用不再经过 `before_tool_call`。
    - 宿主可用 `pending_interrupts(state)` 列出暂停的中断，用 `match_answers(user_input, pending)`
      按处理器同一规则换算 `InteractiveInput` 并找出过期答复。
15. **JiuwenMemoryRail 与 JiuwenMemoryCodingRail 共用逻辑轮次聚合**：
    - `memory/memory_turn.py` 的 `MemoryTurnBuffer` 统一处理开始、回答收集和结束；
      Coding 每个挂载 Agent 独立持有缓冲，并将内层 ReAct 回调归属到对应外层 Agent。
      以实际 `Session.get_session_id()` 隔离暂存，缺失时退到 `InvokeInputs.conversation_id`；
      provider 的 `session_id=""` 仍表示跨会话共享，不作暂存键。无标识时普通轮次照常沉淀，
      中断轮次不暂存。
    - 保存用户原始请求；存在待处理中断时普通文本属于续接，追加而不覆盖原请求。
      无待处理中断的新文本开启新轮次。已完成的 `ask_user` 回调只收集实际归属给
      ASK_USER 的新回答；不收集权限批准、过期回答或 carried 回答。
    - 明确中断、以及空流式结果且会话仍有中断状态时只暂存。正常结束后把原始请求、
      补充文本和问答与最终回复提交一次 `sync_turn`，提交前取出暂存；执行异常、task 取消、错误结果
      或无中断状态的空输出清理本次暂存，不沉淀。
      宿主以普通答案文本表达的“取消问答”或“跳过”仍按已接受的问答传给抽取器，
      不等于 task 取消；本 rail 不改写宿主的交互控制语义，也不保证抽取器总能排除这些标记。
    - 用户侧聚合文本上限 16,000 字符（含截断标记）。超长原请求保留首尾；
      加入问答需腾出空间时原请求最多占剩余预算的一半，补充按完整条目保留最近内容，
      单条放不下则跳过。每个缓冲最多 128 个会话、每轮最多记住最近 128 个回答标识，
      30 分钟未活动的暂存于下一次前台调用时淘汰。后台心跳和 cron 不读写暂存；
      Work 的熔断期间仍维护轮次，结束后清理，仅跳过提交。
    - 暂存不进入 checkpoint；Work 的 `end_session()` 和 `uninit()` 清空其缓冲；
      Coding 的 `uninit(agent)` 仅清空对应 Agent 的缓冲，其余使用者继续运行。
      既有超时、失败处理及 provider 接口不变，不承诺外部写入成功或重启续接。

16. **演进轨迹持有采集到的 GenAI 序列**。采集时直接持有 observability 登记的序列头，pending、窗口和快照
    随对应记录持有该头。快照可在 observability 注册表清空后继续读取。合并、裁剪、事件链重建
    和元数据投影保留紧凑表示。消费者可读取所需属性，`Trajectory.to_otlp()` 导出完整、自包含的
    标准属性。采集时已失效的序列使用既有缺失占位。查找与容量契约见
    [S_14](../agent_teams/S_14_monitor-and-observability.md) 不变量 19。

17. **TaskPlanningRail 的 step 快照与滚回只在续跑边界生效**。`after_react_iteration` 在每轮
    完整迭代后读取 `{workspace}/{session_id}/todo.json`，把整张列表的原文写入 session 状态
    `__step_todo_snapshot__`（`{"exists", "content"}`，缺失时内容为空串），随 step 增量落盘；
    `before_invoke` 仅在 `peek_agent_step_resume()` 非空时把文件滚回该快照。快照仅在 agent 配置`context_engine_config.enable_iteration_checkpoint` 开启时发生（默认开启）；显式关闭时 rail 不做文件读写。快照记录时文件不存在
    则不写文件（fs 无删除接口），由重跑那一轮的 `todo_create` 整表覆盖。读取失败、后端无法判定
    存在性时只记日志，不写状态、不阻断主链路。契约与 step 落盘的其余部分见
    [S_02](../core_runtime/S_02_session-step-checkpoints.md)。

18. **团队 Skill 演进按角色挂载**。团队 Leader 使用 `TeamSkillEvolutionRail`，保留团队自检，
    在显式演进中按 Skill 的原类型准备、调用专用评审并提交。团队成员使用
    `TeamMemberSkillEvolutionRail`，提供经验查询和被动演进。收到误派的显式请求时，
    成员提示要求通过 `send_message` 在当轮向 Leader 回报目标和意图。
19. **团队成员演进轨迹在分发时隔离**。有活动 Team 根 span 时，
    `TeamMemberSkillEvolutionRail` 按 trace ID 和成员名订阅，同一匹配条件限制 span 和转换错误。
    处理器优先读取 `agentteam.member.name`，缺失时读取 `gen_ai.agent.name`。
    独立 Agent 订阅和 Team 全轨迹订阅仍按各自的原有路由工作。
20. **有状态 rail 被 subagent spec 复用时必须 fork**。`DeepAgent.create_subagent` 对 spec
    中的每个 rail 调用 `fork_for_agent()`；没有该方法时复用原对象。持有扫描缓存、pending
    refresh、prompt-builder 绑定或其它 per-agent 运行时状态的 rail 必须实现该方法，只复制
    构造配置，让每个子代理实例从空运行时状态开始。`SkillUseRail` 属于这类状态。子类若增加
    构造依赖，必须覆盖 `fork_for_agent` 并返回同类型实例；`TeamSkillUseRail` 必须保留
    `visibility_provider`。来源见
    [B_20261221_1642](../../bugfix/harness/B_20261221_1642_skill-refresh-shared-subagent-rail.md)。
21. **ContextAssembleRail 只读启用 section 并按需刷新**：`build_context_file_sections`
    通过 `file_keys` 限制读取范围，rail 只读取 `_SYSTEM_CONTEXT_SECTIONS | _ATTACHMENT_CONTEXT_SECTIONS`
    对应的文件；`before_invoke` 重新读取并缓存，`before_model_call` 在同一 turn 内复用缓存；
    写文件类或命令类工具参数涉及 `HEARTBEAT.md` 时由 `after_tool_call` 使该会话缓存失效，
    下一次 model call 重新读取；新 turn 或 `after_invoke` 清理后重新读取。
22. **rail 可中途停止流式回答；回答重新开始前，调用方先收到通知**（`ReActAgent` 流式路径；
    用户文档见“构建 ReActAgent”）：
    - rail 在模型调用的回调上下文上调用 `ctx.request_model_stream_stop(reason)`，流在下一个块处关闭
      （只带流式更新的块也算）。已输出的文本不带工具调用写入对话，空白文本不写入；该回答的工具调用
      全部丢弃、不执行，参数仍在写入的调用也一样。随后本轮接收等待中的引导指令，或执行 rail 的
      强制结束，否则以 `AgentTerminationReason.STREAM_STOPPED`（`"stream_stopped"`）结束，`output`
      为已输出的文本。没有回答在流式输出时请求的停止，在下一次模型调用开始时丢弃；非流式 `invoke`
      不能停止。rail 没有公开的逐块钩子：按内容停止回答的 rail 从自己的任务中调用该方法。
    - `interrupt_stream_on_steer=True`（`ReActAgentConfig` / `DeepAgentConfig`，默认关闭）时，
      引导指令出队（drain）之后到达的指令以同样方式停止该次模型调用的回答，包括在
      `before_model_call` rail 运行期间或重试退避期间到达的；rail 在 `before_steering_drain`
      中留给后续模型调用的指令不停止回答。
    - 模型调用在流已显示内容后重新发起时（无论哪个 rail 请求重试、因何失败，上下文恢复后的重试也算），
      每个流式调用方先收到 `llm_stream_restart` 帧，payload 为
      `{"reason": ..., "retry": n, "result_type": "answer"}`，`retry` 从 1 起按该次模型调用计数。
      调用方应丢弃已显示的回答；部分回答不写入对话。失败的尝试什么都没显示时不发送该帧。
    - `ModelAnomalyDetectionRail` 对中断的 Responses 流（`ResponsesStreamInterruptedError`）无论已显示
      什么都重试，每个会话的每次模型调用最多 `stream_interrupt_max_retries` 次（默认 2），与其他失败的
      重试预算分开计数；被取消的流、上下文长度错误和带“不重试”标记的失败仍不重试。
      `ModelBackupRail`（core）在流被有意取消时，或另一个 rail 已在同一模型上重试中断的流时，
      不切换模型；重试用尽后照常切换到备用模型。

## 接口契约

### 渐进式工具拒绝结果

`ProgressiveToolRail` 拒绝未知工具或未经发现包装链调用的 deferred 工具时，必须跳过执行，
将 `tool_result` 设为 `{"error": <reason>, "success": false}`。`tool_msg` 保留同一拒绝原因及
原调用 ID，供模型纠正下一步调用。收到正常工具消息不代表工具执行成功；宿主应将此结果投影为失败。

```python
# rails/__init__.py 公开导出（__all__ 节选）
AgentModeRail, AskUserPayload, AskUserRail, BaseInterruptRail, BaseSecurityRail,
CodingMemoryRail, ConfirmInterruptRail, ContextEvolutionRail, DeepAgentRail,
EvolutionRail, EvolutionInterruptRail, ExternalMemoryRail, HeartbeatRail,
JiuwenMemoryRail, JiuwenMemoryCodingRail, JiuwenTeamMemoryRail, ModelAnomalyDetectionRail, LspRail, McpRail, MemoryRail, MemberSkillEvolutionRail,
MultimodalContextSummarizerRail, ARCHIVED_SCREEN_PLACEHOLDER,
PermissionInterruptRail, ProgressiveToolRail, SafetyPromptRail, SecurityAllow,
SecurityCheckContext, SecurityDecision, SecurityInterrupt, SecurityReject, SecurityRail,
SessionRail, SkillCreateRail, SkillEvolutionRail, SkillUseRail, SubagentRail,
SysOperationRail, TaskCompletionRail, TaskPlanningRail, Team*Rail, TrajectoryRail,
VerificationContractRail, VerificationRail, ...

class DeepAgentRail(AgentRail):
    def set_workspace(self, workspace: Workspace) -> None
    def set_sys_operation(self, sys_operation: SysOperation) -> None
    async def before_task_iteration(self, ctx: AgentCallbackContext) -> None
    async def after_task_iteration(self, ctx: AgentCallbackContext) -> None

class BaseInterruptRail(AgentRail):
    def approve(self, new_args: Optional[str] = None) -> ApproveResult
    def reject(self, tool_result: object = None) -> RejectResult
    def interrupt(self, request: InterruptRequest) -> InterruptResult
    def add_tool(self, tool_name: str) -> None
    # 子类实现: resolve_interrupt(...) -> InterruptDecision

class BaseSecurityRail(AgentRail):
    def allow(self, new_args: Optional[str] = None) -> SecurityAllow
    def reject(self, ...) -> SecurityReject
    def interrupt(self, ...) -> SecurityInterrupt
    def alert(self, ...) -> SecurityAlert
    def add_tool(self, tool_name: str) -> None
    # 子类实现: run_security_check(...) -> SecurityDecision; supported_events 声明
```

错误 / 返回语义：

- `ApproveResult` 可改写 `tool_args` 后放行；`RejectResult` 置 `ctx.extra["_skip_tool"]`
  让 `ability_manager` **不执行工具**直接返回伪造结果；`InterruptResult` 抛
  `AbortError(cause=ToolInterruptException(...))`。
- `unregister_rail` 幂等；`strip_rails_by_type(rail_types)` 返回移除个数。
- `add_rail` 只排队（pending），不初始化；`register_rail` 三步走：`set_sys_operation` /
  `set_workspace` → `init_rail` → `_register_rail_selective`。

## 数据结构

### rail 状态列表

| 列表 | 语义 | 生命周期 |
|---|---|---|
| `_pending_rails` | `add_rail` / `configure` 排队，未 init | 首轮 `_ensure_initialized` 清空 |
| `_registered_rails` | 已 init + 已注册回调 | 常驻；`unregister` / hot-reload 移出 |
| `_stale_rails` | hot-reload 淘汰的旧实例 | 等待 uninit 后丢弃 |

### 事件路由三集合

| 集合 | 去向 | 成员（摘要） |
|---|---|---|
| `_BRIDGE_EVENTS` | 内层 ReActAgent | `BEFORE/AFTER_MODEL_CALL`、`ON_MODEL_EXCEPTION`、`BEFORE/AFTER_TOOL_CALL`、`ON_TOOL_EXCEPTION`、`AFTER_REACT_ITERATION`、`ON_USER_MESSAGE`、`BEFORE_STEERING_DRAIN` |
| `_OUTER_ONLY_EVENTS` | 外层 DeepAgent | `BEFORE_INVOKE` / `AFTER_INVOKE` |
| `_DEEP_EVENTS` | 外层 DeepAgent | `BEFORE/AFTER_TASK_ITERATION` |

判据：这个事件是谁 `ctx.fire` 的？`react_agent.py` fire 的进 `_BRIDGE_EVENTS`；
`deep_agent.py` fire 的进另外两个。

### 五种典型作用方式

| 方式 | 范本 | 要点 |
|---|---|---|
| 注入 prompt section | `heartbeat_rail.py`（64 行） | `init` 抓 builder 引用，`before_model_call` 里 add/remove，`uninit` 删干净 |
| 注册工具 | `mcp_rail.py` / `sys_operation_rail.py` | 纯 init 型，不参与生命周期钩子 |
| 改写模型输入 | `progressive_tool_rail.py` | `before_model_call` 里直接改写 `ctx.inputs.tools` |
| 拦截执行 | `interrupt/ask_user_rail.py` | 首次 interrupt，resume 后不执行工具、把用户答复当 tool_result |
| 回灌指令 | `task_planning_rail.py` | 全包唯一 `ctx.push_steering(...)`，延到 ToolMessage 写完之后 |

## 与其它 spec 的关系

- rail 挂载点（`_register_rail_selective` / `_ensure_initialized` / `start()`）在
  `deep_agent.py` —— `S_02`。
- `ToolLoopCompactConfig` / `ModelAnomalyDetectionRail` 的模型异常语义 —— `S_02`。
- `TaskCompletionRail` 的 goal 评估接 `goal/` —— `S_11`；`SubagentRail` / `SessionRail`
  接 `subagent_runtime` —— `S_10`；`PermissionInterruptRail` 接 `security/` —— `S_08`；
  `LspRail` 接 `lsp/` —— `S_14`。
- core 事件枚举 / `AgentRail` / `ctx` 控制面（`push_steering` / `drain_steering` /
  `request_retry` / `request_force_finish` / `request_model_stream_stop`）在
  `openjiuwen/core/single_agent/rail/base.py`，属 core 规约管辖，不在本 spec 展开；
  停止流式回答对 rail 的约束见不变量 20。
- 子模块本地扩展（每一个坑的展开、加 rail 清单）见 `openjiuwen/harness/rails/AGENTS.md`。


## Coding 文档记忆

`JiuwenMemoryCodingRail(provider, *, user_id="__default__", scope_id="__default__", agent_id="jiuwenswarm", session_id="")` 从 `openjiuwen.harness.rails` 导出。

- init 注册 Provider 工具和静态提示词；首次 before_invoke 初始化 Provider，普通调用 prefetch(top_k=5)，后台调用传 background=True。
- 同一轮只召回一次；before_model_call 向对应 Agent 的 PromptAttachmentManager 写入记忆来源上下文，整体召回预算 6 秒。
- before_invoke 保存原始请求，after_tool_call 收集有效 ask_user 回答；after_invoke 按不变量 15 聚合完整轮次，仅正常完成且问答非空、非后台时排队 sync_turn。中断只暂存，异常或取消清理；同一 Provider 的写入串行，每次最多 130 秒。
- `attached_agents` 是当前使用者快照。每个 Agent 的工具、静态/动态提示词及缓存独立；移除工具核对 card 身份。
- `uninit(agent)` 不阻塞事件循环；`drain()` 等待写入，`wait_closed()` 等待清理，`aclose()` 卸载全部使用者并等待关闭。Provider 只在最后使用者退出后关闭。
- Provider 初始化失败不会回退到其他 Rail；此处不决定宿主的模式选择、项目标识或数据迁移。


### Coding 记忆异常隔离与共享辅助入口

`JiuwenMemoryCodingRail.init` 跳过没有有效名称的工具 schema；工具注册或静态提示词装配异常时，撤回该 owner 的部分注册，Agent 主流程继续运行。卸载单项工具、静态提示词或动态上下文失败，不中断其余清理及最后一个 owner 的排空写入、关闭 Provider。

`JiuwenMemoryRail` 提供静态辅助入口 `resolve_user_text_for_memory`、`is_background_run`、`build_memory_context_block`、`extract_assistant_output`、`unwrap_jiuwenswarm_envelope`，供同层记忆 Rail 共享上下文解析；保留原带下划线名称兼容既有调用，解析与返回语义不变。

## Team 文档记忆

`JiuwenTeamMemoryRail` 从 `openjiuwen.harness.rails` 导出，沿用 Coding Rail 的身份、工具、写队列和排空机制。每位回答者持有自己的 Rail。宿主 Provider 使用 `sync_turn(..., sources=...)` 接收结构化来源。`sources[].id` 在单次提交内唯一，用于引用本次来源证据。Core 不决定成员权、项目键、落点、模型或共享 Runtime。

含可信真人来源的成功回合可触发回写。宿主标记的原文和已接受的 `ask_user` 答复属于真人来源，问题正文属于 Agent 上下文。匹配卡片选项时，来源额外提供已选项说明和问题，上送的证据正文仍是用户答复。异常、取消、暂停中的回合和纯内部对话不触发人机回写。

子任务验收可触发回写。验收以任务 ID、任务修订号和评审轮次去重。任务提交与成功执行回复可精确关联时一起提交，验收可等待该轮的最后回复，任务状态流转和通知照常进行。没有实质交付文本时跳过抽取。回合退出时清理活动交付记录，包括所有者解绑和来源处理异常。团队收尾不等待记忆写入。`close_in_background() -> None` 立即停止新提交并幂等托管旧 Rail，不暴露可取消的清理 Task；后台按原顺序排空已有写入，再关闭 Provider。托管任务由进程级集合持有并观察异常，单项失败或超时不阻断后续写入。需要等待时统一使用 `aclose()`，等待者取消或超时不取消同一次清理；退役 Rail 不可重新挂载。

任务交接不保证抽取成功、下一轮立即可见或进程退出后恢复。运行中的事件循环和 Provider 须保留到任务结束；SDK 已受理的操作在外层超时后仍可能执行，资源实际释放遵循宿主契约。普通 Work、Coding 的关闭语义不变。

## JiuwenMemoryRail 的卸载清理

`uninit(agent)` 同步移除所属工具、提示词与轮次缓存，并立即将 Rail 标记为未初始化。
有运行中事件循环时，Provider 清理由该循环的后台 Task 执行，Rail 保存任务引用，
不得在循环线程内同步等待 Future；无运行中循环时使用 `asyncio.run()` 完成同一清理流程。
同一挂载周期内重复卸载只调度一次清理。会话末抽取开关及卸载前的初始化状态在调度前捕获，
先执行可选 `on_session_end`，再关闭 Provider；关闭保留 10 秒超时与异常日志。
`await wait_closed()` 等待已调度的清理流程结束；尚未调度时直接返回，可以重复等待。
宿主须在结束事件循环或复用 Provider 前调用它；`uninit()`/`unregister_rail()` 返回不代表
异步清理完成。取消等待者不会取消清理任务，但宿主仍需保持循环运行并再次等待收尾。
`init()` 在旧清理仍进行时抛出 `RuntimeError`，且不改变工具、提示词或挂载状态；
宿主先 `await wait_closed()`，再重新挂载。同一实例不允许跨周期并发清理，单任务引用足够。
不同 Rail 共用同一 Provider 时，由宿主保证旧 Rail 收尾后再交给新 Rail。

```python
await agent.unregister_rail(rail)
await rail.wait_closed()
# 此后可以结束事件循环，或重新挂载/复用 Provider。
```

这只约束 Work 的 JiuwenMemoryRail，不改变通用 Rail 接口或 Coding/Team 的关闭契约。
宿主自身对后台写入和 Provider 的等待仍可能产生实际耗时，不能把非阻塞卸载等同于瞬时释放。
