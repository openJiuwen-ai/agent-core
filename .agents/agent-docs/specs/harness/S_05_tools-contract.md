---
title: S_05 工具契约
author: yangzequ
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: S_05_tools-contract
type: S
modules:
- openjiuwen/harness
files: []
author_email: yangzequ1@huawei.com
---

# S_05 工具契约

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/harness/tools/`（130 文件）、`openjiuwen/harness/schema/task.py`、`openjiuwen/core/foundation/tool/base.py`（`Tool.render_for_llm`） |
| 最近一次修订日期 | 2026-12-28 |
| 关联 feature | `F_04_tool-result-llm-rendering.md`、`F_05_browser-task-integrity.md`、F_12_browser-jev-shared-observation、F_13_browser-local-decision-loop、F_21_cua-desktop-subagent、F_23_progressive-tool-discovery-metadata、F_20261104_1720_tool-execution-environment |

## 范围 / 边界

### 宿主侧任务管理

- 宿主通过 `DeepAgent.set_background_task_state_callback` 订阅当前交互的状态变更。显式开启 `allow_manual` 后，前台进程及管道就绪才产生候选。手动交接和自动阈值由同一次等待决定，保留原 PID、计时、输出和硬截止。手动额度不足保留前台执行。
- `list_background_tasks` 同时返回候选和已交接任务。状态回调只标明变化类型，不传任务详情；宿主按需重读完整快照。终态在进程清理结束时登记，与回执确认、完成通知和句柄释放分开。
- `remove_background_task(task_id)` 只删除当前交互中指定的已结束记录。删除成功返回 `True` 并发出一次 `removed` 状态变化。运行中、其他会话或已不存在的记录返回 `False`，不触发推送。后续通知投递不得恢复已删除记录。

### 工具后台策略声明

- `ToolCard.background` 是框架内部配置，不改变 `ToolInfo` 或模型的调用参数。旧卡片可省略此字段，默认值为 `allow_background=False`、`allow_auto_background=False`、`auto_background_after_ms=60000`、`excerpt_max_chars=4000`。本地 Bash / PowerShell 卡片同时开启 `allow_background` 与 `allow_auto_background`。
- `AbilityManager.tool_registry` 按工具名称记录注册时的策略，只保存已成功注册且启用后台能力的卡片策略。卸载工具或用关闭后台能力的卡片替换时，`get_policy(name)` 返回 `None`；拒绝同名注册不影响旧策略。
- 仅登记策略不会启动后台任务。原权限检查通过后，已登记的本地 Bash / PowerShell 还需挂载 `ToolRuntime` 且存在完成回调，才支持显式后台；自动转后台还要求 `allow_auto_background=True` 且 `auto_background_after_ms` 为正数。Bash 和 PowerShell 对模型都只公开 `run_in_background`。PowerShell 兼容旧名 `background`，仅在新参数缺省时读取旧名；`true` 请求立即交接，`false` 或不传仍服从已启用的阈值。`allow_auto_background=False`、阈值为 `None` 或非正数时不自动转后台。命令硬超时不晚于阈值时按硬超时处理，不交接。兼容回执仅返回 PID 时不承诺通知。
- 显式请求在进程就绪后交接；自动路径从进程及管道就绪起等待。命令先完成时仍按原前台契约返回完整结果；到期仍在运行时在同一 `invoke()`、同一进程和原硬截止时间下交接，释放完整前台缓冲并保留已有输出尾部。回执关联原 `tool_call_id`，元数据包含 `background_task_id` 和 `background_pending=true`。两种交接共用启动回执，提示模型不要轮询、查输出文件或用 sleep 等待；用户要求任务 ID 时立即报告，无其他工作时结束本轮。受管进程始终不进入旧会话进程表。
- 硬截止先到或与等待阈值重合时不交接，前台收到超时错误；交接后的超时则先清理进程再产生 `timed_out`。默认每会话最多 8 个后台任务，自动路径仅在交接时检查容量，超限只停止本次调用。交接前由当前 turn 的取消权回收；之后由 `cancel_task`、硬超时或 `terminate_session` 回收。回执和完成事件不附输出文件路径。
- `mark_receipt_written(task_id)` 与执行终态、摘录收尾都发生后，完成回调只触发一次。`discard_receipt` 丢弃未写入回执的任务；取消与旧会话代次不通知。任务查询和控制只供框架调用。
- ReAct 在原工具回执进入模型上下文后才确认该任务；收尾时核对未确认的回执，确认不存在时丢弃任务。完成通知进入会话独立队列，由当前可接收的轮次在原 steer 之后、模型请求之前认领，不复用用户输入队列。
- 通知为框架内部 `UserMessage`，带稳定通知 ID、发起轮与任务 ID。通知不是用户输入或授权，命令输出是不可信数据；提示模型每项任务只汇报一次，若另有前台结果则分开汇报并标出后台任务 ID。上下文写入成功才出队；写入结果不明时先核对消息 ID。最终文本输出完成后，仍有模型预算且轮次尚未收尾才允许追加一步。
- 空闲系统轮由同一 supervisor 在普通待办和普通 follow-up 后选取，遇到交互等待时不选取。无合适读端时唤醒宿主，以单独请求 ID 接入输出；系统轮没有普通用户输入。连续系统轮达到 `max_background_system_turns`（默认 8）时继续汇报已完成任务，但不启动后台任务。
- 实施与验证见 [F_20261208_0936_background-tool-execution](../../feature-impl/F_20261208_0936_background-tool-execution.md)。

### 单工具调用超时

- `ToolCard.call_timeout` 是有限正数或 `None`，默认 `DEFAULT_TOOL_CALL_TIMEOUT=300` 秒。显式字段优先于兼容保留的 `properties["resilience"]["timeout_s"]`；`None` 仍受 `MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT=3600` 秒兜底约束。该兜底值不截短显式正数配置，例如 `task_timeout_s=7200` 表示 7200 秒。
- `DeepAgentConfig.tool_call_timeouts` 支持 `tools[ToolCard.name]` 和 `mcp[server_name][原始工具名]`。注册表保留原卡片对象，保证 `ability_manager.get(name) is tool.card`，供 rail 卸载时核对归属；超时覆盖单独保存在各 agent 的执行策略卡片中，不修改共享资源的超时。缺省值和显式 null 在序列化后仍须可区分。
- 跨模块读取卡片预算使用 `AbilityManager.resolve_call_timeout`；读取包含配置与输入参数的调用预算使用 `manager.get_tool_call_timeout`。浏览器等需要进一步收紧预算时，通过 `manager.get_tool_timeout_card` 操作执行策略卡片，不替换注册表中的卡片。
- 主 agent 与通过 `create_subagent` 创建或复用的子 agent 继承相同配置。复用实例只更新配置和能力管理器的超时策略，不能因此重建 rails 或清除运行状态；子实例尚未 configure 时跳过其空配置，仍更新能力管理器的策略。
- 普通工具的输入相关预算不能扩大显式 `call_timeout`。`task_tool` 按目标子 agent 类型选择任务预算；`subagent_wait` 按实际等待参数计时。
- 渐进式 `tool_call` 外层取目标工具完整外层预算加 10 秒，仍走原授权、回调和工具执行链。MCP 目标的完整预算包含通信清理时间。
- MCP 通信收到完整调用预算，外层增加 10%（最少 5 秒、最多 60 秒）；120 秒对应外层 132 秒。`None` 兜底不加余量。注册路径和 resource_mgr 回退路径一致。
- 验证入口：`tests/unit_tests/core/single_agent/test_tool_timeout_configuration.py`、`tests/unit_tests/harness/test_tool_timeout_inheritance.py`。

本规约定义 harness 的工具（tools）子系统契约：工具形态、注册/发现、分组工具、描述与
i18n、工具生命周期。`tools/` 是 harness 最大的子模块（130 文件），但每类只钉**契约**，
具体工具的 docstring / 实现细节不在此展开。

具体覆盖：

- 工具返回形态 `ToolOutput`（定义于 `core/foundation/tool/schema.py`，经 `tools/base_tool.py` 再导出）
  与面向模型的结果渲染 `Tool.render_for_llm`。
- 工具组：shell（`tools/shell/`）、web（`tools/web/`）、multimodal
  （`tools/multimodal/`）、subagent（`tools/subagent/`）、skills（`tools/skills/`）、
  worktree（`tools/worktree/`）、lsp_tool（`tools/lsp_tool/`）、browser_move /
  mobile_gui / cua（`tools/cua/`）/ tool_discovery。
- 根级单片工具模块：`filesystem.py`（Read/Write/Edit/Glob/ListDir/Grep）、`code.py`、
  `todo.py`、`goal.py`、`ask_user.py`、`cron.py`、`mcp_tools.py`、`memory.py`、
  `coding_memory.py`、`compression_recall.py`、`agent_mode_tools.py`。
- 会话工具组 `SessionToolkit`（`tools/subagent/session_tools.py`）。

不在本规约范围内：
- 工具的权限生效（PermissionEngine / file guard）—— `S_08`。
- 具体 preset 子代理的构建（browser/code/research/verification）—— `S_18`。
- LSP 工具背后的 LSP 子系统—— `S_14`。
- prompt section 的具体文案—— `S_06`。

## 不变量

1. **`ToolOutput` 是工具的统一返回形态**（定义于 `core/foundation/tool/schema.py`，
   `tools/base_tool.py` 再导出）：`success: bool`、`data`、`error`、`extracted_content`、
   `include_extracted_content_only_once`、`long_term_memory`。工具失败必须 `success=False` +
   `error`，不抛裸异常上抛宿主。
2. **工具注册走 `DeepAgent` / rail 的卡片机制**：工具以 `Tool | ToolCard` 形态存在，
   `card.name` 是身份（`_tool_identity` / `ability_manager.get(name)` 强校验）；新增工具
   不得复用已有 card.name。卸载先校验 card 身份（见 `S_04` 不变量 7）。
3. **工具发现**：`tool_discovery/` 提供 `ToolSearchTool` + bm25 检索
   （`tool_discovery/bm25.py`）以及固定的 `ToolCallTool` 包装器。模型先搜索并授权 deferred
   工具，再经 `tool_call` 交给原 `AbilityManager` 生命周期执行；`ListSkillTool` /
   `SkillTool`（`tools/skills/`）负责技能类工具。工具卡可在
   `properties["progressive_discovery"]` 中声明 `display` 语言摘要与 `aliases` 检索别名；
   `display` 的语言键按去空白、小写化匹配，`cn` / `zh` 互为别名，缺少当前语言摘要时
   回退原始工具描述而不跨语言选取。摘要选择与目录渲染共用 prompt builder 优先、rail
   配置回退的 `cn` / `en` 语言结果。它们只扩充目录展示和 BM25 索引，不进入 `ToolInfo`、
   调用 schema 或单工具授权指纹。
   索引版本必须包含这些发现元数据，原地修改别名也会触发重建。未声明或格式错误时保持
   原名称、描述和参数的旧检索行为。
4. **工具分组簇**：
   - web：`create_web_tools()`（fetch / free_search / paid_search）+ `WebFreeSearchTool` /
     `WebFetchWebpageTool`；`is_free_search_enabled()` / `is_paid_search_enabled()` 门控。
     付费搜索卡片的描述和 `provider` 枚举仅包含 `auto` 与当前配置了非空 Key 的供应商。
     调用时重新读取配置：已移除的供应商和失效的环境变量覆盖回退到当前可用供应商，
     不进入未配置供应商的 runner；全部 Key 移除时不注册工具，也不发出付费请求。
     热重载不能因卡片 ID 相同而保留旧的付费搜索描述或参数枚举。
   - vision/audio：`create_vision_tools()` / `create_audio_tools()`；由 `VisionModelConfig`
     / `AudioModelConfig` 门控（`S_01` 不变量 8）。
     `audio_transcription` 对 `gpt-4o-transcribe`、`gpt-4o-mini-transcribe`、`whisper-1`
     和 `FunAudioLLM/SenseVoiceSmall` 忽略大小写精确匹配，使用 `/audio/transcriptions`
     的 multipart 文件上传；请求保留原始模型名。其他模型（如 MiMo、Gemini）继续使用
     `/chat/completions` 的 `input_audio`。SiliconFlow 的 `base_url` 应为
     `https://api.siliconflow.cn/v1`，不含接口后缀。本路由不改变 `audio_question_answering`，
     不代表 SenseVoice 支持音频问答。
     Chat 音频编码将 `audio/wav`、`audio/wave` 和 `audio/x-wav` 统一为 `wav`，
     避免不同平台的 MIME 数据库把同一 WAV 文件误标为 `mp3`。
   - todo：`TodoWriteTool`（`todo_write` 整表写入），由 TaskPlanningRail 绑定运行时 SysOperation。
   - goal：`SubmitGoalReportTool` / `GetCurrentGoalTool` + `GoalReportSink`（接 `S_11`）。
   - 计划模式：`EnterPlanModeTool` / `ExitPlanModeTool` / `SwitchModeTool` +
     `resolve_plan_file_path` / `get_or_create_plan_slug` / `generate_word_slug`。
   - session：`build_session_tools()`（`SessionsListTool` / `SessionsSpawnTool` /
     `SessionsCancelTool`）+ `SessionTaskRow` + `SessionToolkit`；spawn 任务类型
     `SESSION_SPAWN_TASK_TYPE = "session_spawn_task"`（见 `S_03` 不变量 9）。
   - subagent：`SubagentSpawnTool` / `SubagentWaitTool` / `SubagentListTool` /
     `SubagentSendInputTool` / `SubagentCloseTool` / `SubagentResumeTool`
     （`tools/subagent/subagent_tools.py`），消费 `subagent_runtime` —— `S_10`。
   - worktree：`WorktreeManager` / `WorktreeConfig` / `WorktreeLifecyclePolicy` +
     `EnterWorktreeTool` / `ExitWorktreeTool`（`tools/worktree/`）。
   - shell：`BashTool` / `PowerShellTool` / `CodeTool`（`tools/shell/` + `code.py`）。
     本地 Windows 前台 Bash（auto / powershell）及 PowerShell 对可识别的单条字面量
     `Start-Process -Verb RunAs` 即使省略 `-Wait` 也等待子进程退出，不在启动时返回。
     超时不代表提权进程已停止。原命令先经权限、白名单、沙箱检查；
     invoke 与 stream 末态使用同一 `data.windows_elevation`，启动错误码与子进程退出码分离。
     仅启动阶段的 Win32 1223 表示取消，5 表示访问被拒；无有效状态或等待超时为 unknown。
     不从普通失败自动提权，不重试，不处理密码。见 [修复记录](../../bugfix/harness/B_20261218_1144_windows-uac-result.md)。
     Bash / PowerShell 前台命令的执行期限取输入 `timeout`，经校验后默认 300 秒，
     上限分别由 `BASH_TOOL_MAX_TIMEOUT_SECONDS` / `POWER_SHELL_TOOL_MAX_TIMEOUT_SECONDS` 控制（默认 3600 秒）。本地 Shell 的普通与
     流式执行均直接使用调用方传入的期限，不再读取 `JW_EXECUTE_CMD_MAX_TIMEOUT` 截断。
     `Tool.get_call_timeout(inputs, default_timeout=...)` 是实例级调用预算扩展点：默认保留
     AbilityManager 从卡片或默认值解析的预算；Bash 和 PowerShell 前台覆写为执行期限加 30 秒清理窗口，
     供杀进程、收集已有输出和回传结果使用，执行本身不会延长。注册与资源回退两条调用路径
     均使用该扩展点；启用调用追踪、资源返回代理对象时也必须保留该行为，不能因代理不是
     `Tool` 子类而退回默认预算。未提供可调用扩展点，或返回值不是非布尔 int/float 的工具，保持卡片预算；
     不能将动态代理生成的占位对象或字符串当作秒数传入超时控制。
     旧 PID 兼容路径的启动仍使用原调用预算；受管后台任务的硬截止时间受命令 `timeout`、框架硬上限和适用的显式工具预算约束。
     `SysOperation.work_config` 只读属性提供实际生效的本地配置，远程沙箱模式返回 `None`。
     本地 `restrict_to_sandbox=True` 时，Bash / PowerShell 的超长前台输出保存到有效沙箱
     范围内的 `.outputs/` 子目录。优先选当前 workspace、cwd、project root 中可访问的位置，
     显式 `sandbox_root` 是访问边界，也可作为保存位置的回退。输出目录按符号链接解析后
     校验范围。写入逐级拒绝符号链接和 Windows reparse point，POSIX 使用目录描述符，
     目录描述符的打开与关闭在同一上下文管理器中通过 `try/finally` 成对执行，
     Windows 在写入期间持有仅允许读取共享的目录句柄，阻止原地设置 reparse point 及重命名替换。
     Windows 目录保护和暂存文件发布通过同一上下文管理器取得文件句柄，
     使用 Windows 调用约定绑定接口，并在正常及异常退出时通过 `finally` 关闭句柄。
     完整内容先写入排他创建的暂存文件，
     再原子发布，并核对发布后的路径与文件身份。普通、流式最终结果和超时已有输出
     在保存成功时返回可回读路径，文件跨工具调用保留，供后续 `read_file` / 搜索调用使用。
     保存遇到路径、权限或 I/O 错误时返回有长度限制的首尾预览及保存失败说明，工具的命令
     成功状态与退出码由执行结果决定。受限模式找不到授权保存位置时通过该降级路径返回。
   - cron：`create_cron_tools()` + `CronToolContext` / `CronToolBackend`(Protocol)。
   - memory：`MemorySearchTool` / `MemoryGetTool` / `ReadMemoryTool` / `WriteMemoryTool` /
     `EditMemoryTool` + `CompressionRecallTool` + `CodingMemory{Read,Write,Edit}Tool`。
   - mcp：`ListMcpResourcesTool` / `ReadMcpResourceTool`（`tools/mcp_tools.py`）。
5. **会话工具与 session 强绑定**：`SessionToolkit` 是注入给 DeepAgent 的
   `set_session_toolkit(toolkit)`（`S_02`）；session 工具状态存 `SessionTaskRow`，
   消费方是 `task_loop/session_spawn_executor.py`。
6. **任务计划工具**：`create_task_tool()`（`TaskTool`，`tools/subagent/task_tool.py`）与
   todo 工具族共同构成任务计划面；task 卡的 schema 见本 spec 数据结构的 `TaskPlan` / `TodoItem`。
7. **工具描述与 i18n**：工具描述默认经 `prompts/tools/` 模板渲染；`LspToolMetadataProvider`
   （`tools/lsp_tool`）是 LSP 工具描述的唯一提供者 —— `S_14` / `S_06`。
8. **工具装载顺序**：默认 `create_deep_agent` / `DeepAgentConfig.tools` 直接进入
   `ability_manager`；显式 `tool_registration_mode="event"` 时，被选中的具体启动 `Tool`
   通过 `tool.register` 事件完成同一绑定，未选中的 concrete `Tool` 和纯 `ToolCard` 仍按
   legacy / 卡片路径装载。rail init 再动态加工具
   （`SysOperationRail` 100 先铺文件系统/shell 工具，见 `S_04` 梯队 100），并在每个 rail
   初始化后 flush 事件队列。工具分批装载的时序语义由 rail priority 保证；事件失败不得静默
   回退到直接登记，未完成项保留以便重试。
9. **Browser 默认工具面保持紧凑**：`browser_capabilities=None` / `[]` 只选择 `core`，
   加上两类 Probe、Batch、可选意图/验证入口 browser_phase 和受限 offload recall。其他 MCP 工具通过显式 capability 启用；
   `unsafe_dev` 与 `advanced_code` 同选时以前者替换后者。不支持图像输入时过滤截图工具。
   取消、健康检查、custom-action discovery 是可显式装配的 Python Tool，不是 capability
   自动注入的工具。runtime 内部 transport 的代码执行器不等于模型可见工具面。
   完整清单和当前行为统一见[浏览器子智能体](../../../../docs/zh/2.开发指南/API文档/openjiuwen.harness/subagents/浏览器子智能体.md)。
10. **Browser 可恢复错误不消耗模型回合**：generation 刷新、单步骤 Batch primitive 改写、
    真实详情链接导航、无歧义参数别名和新标签页 URL 等待由 runtime 确定性处理；只有
    无法唯一解析目标或页面语义确实不充分时才把紧凑错误返回模型。
    Probe 确定性脚本异常保留原错且不重跑；当前页 fragment、JavaScript 链接和状态控件保留 click。
    Batch 接受当前 generation 的原生 AX ref 或 PageState target；排序等待消费已解析目标的实时状态。
11. **模型读到的工具结果文本只来自 `Tool.render_for_llm`**：`AbilityManager` 构造工具结果
    `ToolMessage` 时对工具实例调用 `render_for_llm(result)`；结构化结果原样留在
    `ToolCallInputs.tool_result` 给 rail / 事件 / 日志。默认实现（`render_tool_output`）：成功取
    `data["content"]`（`data` 为字符串直接用，无 `content` 的其它载荷序列化为 JSON），失败取
    `error`（为空回落载荷），空结果给占位文本；非 `ToolOutput` 结果为 `str(output)`，
    带 `multimodal` 列表的裸 dict 除外：去掉 `multimodal` 后按上面的载荷规则渲染，base64 不进文本。
    - `data` 没有 `content` 的工具**必须覆写** `render_for_llm` 给出纯文本，JSON 兜底只是最后防线；
      浏览器 runtime 工具例外——`BrowserRuntimeRail` 按 JSON 解析其消息，保持默认 JSON。
    - 返回裸 dict 的工具（todo / goal）不改返回形态（CLI todo 视图解析其 `str()`），只覆写渲染。
    - 函数式工具经 `LocalFunction(..., render=...)` 定制，无需子类化。
    - 自定义渲染抛异常时记录日志并回落默认渲染；返回缺失或纯空白文本时也回落默认渲染。
      空结果的说明使用已有的成功/失败状态，没有明确状态则使用中性说明；失败无错误说明但有载荷时，
      保留失败提示及载荷。工具已执行（可能有副作用），不能因渲染失败转成执行错误并触发重试。
    - **渲染只作用于发给模型的 `ToolMessage.content`，绝不改写结构化结果**：流式出口
      （`ToolTrackingRail` 的 `str(tool_result)`、native harness `_ObservationRail` 的
      `to_json_safe(tool_result)`）与 observability 读的都是 `tool_result`，上层服务依赖其结构做
      判断与展示。因此 `McpToolResult` 保持独立模型（不继承 `ToolOutput`，序列化不多字段）。
    - **流式工具结果同时带结构化字段与渲染文本（独立字段）**：`tool_result` 流式块在原字段之外
      增加 `rendered_result`——模型实际读到的文本，由 `resolve_tool_result_text(inputs, exception)`
      取值（`core/single_agent/ability_manager.py`，与 `AbilityManager.execute` 共用
      `resolve_tool_message` 这一条规则：正常 / 跳过取 `inputs.tool_msg`，工具抛异常取
      `AbilityExecutionError.tool_message`）。展示侧（CLI 渲染器、subagent activity / transcript）
      优先读 `rendered_result`，缺失才回落旧字段；不得再用 `str(tool_result)` 生成展示文本。
    - 产出 `tool_result` 流式块的 rail（`ToolTrackingRail` / `_ObservationRail`，priority 5）必须
      晚于所有改写 `tool_msg` 的 rail，`rendered_result` 才是最终文本。
    - `structured_result` 暂不输出；`ToolTrackingRail` 的字符串 `tool_result` 是兼容字段。待 UI 迁移
      到结构化数据后，该兼容字段与基于其字符串的解析逻辑全链路移除。
    - `tool_call` 包装器不重新渲染目标结果：结构化结果保持 `{"name", "result"}` / 原 `error`，
      目标工具已渲染（含 AFTER_TOOL_CALL 改写）的消息文本放在 `RelayedToolOutput` 的私有属性里，
      不进 `model_dump` / `str()`，只由 `ToolCallTool.render_for_llm` 读取。目标结果带
      `data["multimodal"]` 时，包装器把这份图片列表移到自身 `data["multimodal"]`（嵌套的
      `result` 不再带它），图片照常送达模型，且只序列化一次。
    - 工具图片走 `data["multimodal"]`（`type="image"`、`data:image/` 开头的 `data_url`，判定由
      `tool_result_image_items` 统一给出）：代理在该批工具消息之后追加
      一条用户消息交给模型。该消息带元数据 origin `harness_internal`、source kind `tool_result_images`
      （`OPENJIUWEN_MESSAGE_SOURCE_KIND_TOOL_RESULT_IMAGES`），不是用户请求：找用户请求或新一轮时
      按元数据识别，不匹配说明文字。结果本身是裸 dict 时读其顶层 `multimodal`（`BrowserRuntimeRail` 把
      结果解包为 dict；它写工具消息文本、回执和证据时先取出图片，结束后再放回）。图片项带 `"keep_in_context": False` 时，只在模型对它作出回答之前出现
      在发给模型的窗口里；之后窗口中该图片替换为一句说明文字。存储的上下文不改，失败重试、暂停
      恢复时图片仍在。不带该键的图片每次都发送。
    - 外部协议出口（team MCP server / Claude SDK MCP / skill CLI / 被动成员执行器）同样调用
      `render_for_llm`，保证与进程内模型看到的文本一致。
12. **Browser Batch 按顺序验证执行目标**：完整 schema 在执行前检查；DOM 唯一性、可见性和
    可操作性在每个步骤执行前检查，允许前序等待或操作使后续目标出现。generation 绑定目标
    不得跨导航复用。未执行的校验失败带 `executed=false/state_changed=false`；已执行前序
    步骤后的失败保留 `partial`。只有明确 `optional` 的步骤失败才继续。
13. **可执行数据不是展示文本**：URL、selector、target/generation 标识完整保留；紧凑投影
    超过容量时删除整项或省略字段，不产生貌似可执行的截断链接。滚动 transport 最长等待
    15 秒（仍受更短的任务期限约束），点击和脚本等副作用操作超时不能自动重放。

14. **Browser 管理与执行分离**：browser_phase 只更新意图/读取核验，不占页面动作预算；
    逐步骤执行回执保留部分完成与未派发事实。业务验证在 llm/hybrid 中一致，见 S_18 / F_10。
15. **Browser 输入与回执可恢复**：常用交接只暴露 objective、当前对象/操作/字段值和读取词；
    旧显式条件按 kind 声明字段，set/verify 的完整兼容入口仍分开严格校验；错误包含
    字段路径和修正方向，绑定目标来自同一当前 guarded registry。执行器确认的反馈文本保留
    在 journal，但不能替代业务读数。原生工具和 Batch 共用执行安全边界，见 F_17。
    `browser_phase verify` 的 `inspect_cart:true` 仅执行固定 DOM 读取，返回 reader 线索；不认证
    完整性、不修改页面或关闭基线。cart_delta 的 requirement_id 允许重绑 reader，不允许改写原基线/增量。

## Browser 运行时减法（F_17，当前契约）

阶段计数、自然语言验收和可选条件只提供诊断，不阻断一般动作。删除阶段次数上限、
三次核验读取配额、重规划试探/拒绝终止和价格区间特判。总截止时间、迭代数、单次等待、
权限、串行派发、精确目标校验及真实未知效果保护保持有效。

cart_delta 仅是可选工具读数，不再要求动作先建立基线，不因成功点击强制进入核验协议，
普通观察不自动附加购物车 RPC。当前意图替换旧条件；journal 未知效果不会随之消失。
authoritative_browser_result 保留兼容名，但权威范围限于执行/观察；业务完成由 LLM
结合原始目标与本任务观察判断。acceptance、missing_conditions 和自动字段缺口是提示，
不能推导“任务已认证”或“页面被锁住”。工具日志证明动作未发送时记录未派发；真实未知
效果仍禁止盲重放。该行为同时适用于 llm/hybrid，不再由 strict/lean 切换执行真值。

此前 F_10/F_12/F_13/F_16 中与本节冲突的预算、自动证明和试验开关约定由本节取代。
详见 [F_17](../../feature-impl/F_20261007_browser-runtime-reduction.md)。

## 接口契约

```python
# core/foundation/tool/schema.py（harness 经 tools/base_tool.py 再导出）
class ToolOutput(BaseModel):
    success: bool
    data: Any | None = None
    error: str | None = None
    extracted_content: str | None = None
    include_extracted_content_only_once: bool = False
    long_term_memory: str | None = None

# core/single_agent/ability_manager.py
def resolve_tool_message(inputs: ToolCallInputs, exception: BaseException | None) -> ToolMessage | None: ...
def resolve_tool_result_text(inputs: ToolCallInputs, exception: BaseException | None) -> str | None: ...

# core/foundation/tool/base.py
class Tool:
    def render_for_llm(self, output: Any) -> str: ...     # 子类覆写以定制模型文本
def render_tool_output(output: ToolOutput) -> str: ...   # 默认渲染规则
def render_payload_text(data: Any) -> str: ...           # data["content"] / 字符串 / JSON 兜底

# harness/tools/base_tool.py
def render_fields(fields: Mapping[str, Any], *, separator: str = "\n") -> str: ...  # 扁平记录 → key: value

def create_web_tools(...) -> list[Tool]
def create_vision_tools(...) -> list[Tool]
def create_audio_tools(...) -> list[Tool]
TodoWriteTool(workspace, language="cn", agent_id=None, *, operation=None)
def create_cron_tools(...) -> list[Tool]
def create_task_tool(...) -> Tool
def resolve_subagent_task_timeout_s() -> float   # tools/subagent/task_tool.py
def build_session_tools(...) -> list[Tool]
def is_free_search_enabled() -> bool
def is_paid_search_enabled() -> bool

class SessionToolkit:
    # 会话列表 / spawn / cancel 的宿主能力面
    ...

class SessionsListTool(Tool): ...
class SessionsSpawnTool(Tool): ...
class SessionsCancelTool(Tool): ...

class SubagentSpawnTool(Tool): ...
class SubagentWaitTool(Tool): ...
class SubagentListTool(Tool): ...
class SubagentSendInputTool(Tool): ...
class SubagentCloseTool(Tool): ...
class SubagentResumeTool(Tool): ...

class EnterPlanModeTool(Tool): ...
class ExitPlanModeTool(Tool): ...
class SwitchModeTool(Tool): ...

def resolve_plan_file_path(workspace_root: str, plan_slug: str) -> Path
def get_or_create_plan_slug(workspace_root: str) -> str
def generate_word_slug() -> str

class WorktreeManager: ...
class WorktreeConfig(BaseModel): ...
class WorktreeLifecyclePolicy(str, Enum): ...
```

错误 / 返回语义：

- `SubagentResumeTool` 恢复实例但不投递任务；返回 `idle` 时在 `message` 中明确说明
  本次调用未执行新任务。用户只要求恢复时保持待命，有后续输入才调用 `send_input` + `wait`，
  不因 `idle` / `turn_outcome=completed` 立即关闭。`restored=false` 表示实例已存活，
  不应通过 `close` + `resume` 重试；运行中实例不附加空闲待命提示。
- 可恢复的工具错误一律以 `ToolOutput(success=False, error=...)` 返回，不抛裸异常。
  `ToolInterruptException` 属于用户交互控制流，所有工具包装层必须原样传播，具体契约见
  `S_04`。经包装层进入中断状态的 deferred 工具在 resume 时重新执行原 wrapper call，
  由 wrapper 在保留的搜索授权下再次分发 target；审批请求仍使用 target call ID。
- `get_or_create_plan_slug` 缺 workspace_root → 抛；plan 文件路径经 `resolve_plan_file_path`
  固定解析（`<workspace_root>/<slug>/plan.md` 形态，实际以 `agent_mode_tools.py` 为准）。
- `WorktreeManager` 操作失败抛 `GitError` / `WorktreeLockTimeout`（`tools/worktree/`）。
  `GitBackend` 基线解析默认**本地优先**、不读 `origin/HEAD`、不 fetch：当前检出的本地
  分支 → 本地 `main/master/develop` → 已存在的 `origin/main/master/develop` → 游离 HEAD
  → 空仓库建空初始提交；每一步都按全限定引用（`refs/heads/…` / `refs/remotes/origin/…`）
  验证可解析。成员因此能看到用户未推送的本地提交。`GitBackend(remote_base=True)` 是
  远程 worktree 节点专用的**远端优先**解析（`WorktreeRemoteHandler` 构造时置位）：节点
  上框架自己的克隆从不推进本地分支，故沿用 `get_default_branch`（验证 `origin/HEAD`，回退
  依次识别 `main/master/develop`、最后才是当前分支）→ 缺失时 fetch → fetch 成功也须再次
  解析 `origin/<branch>`，失败回退本地 HEAD，不用不受控的 `FETCH_HEAD`。两种解析都以已
  解析的固定 SHA 创建工作树，展示元数据保留基线引用名，不切换或修改用户分支。

### EditFileTool 后端条件写

普通编辑仅在文件系统明确声明 `supports_conditional_write=True` 时传入
`expected_content_sha256`；未声明支持的后端使用普通写入，保留读前检查、文件变更检查及原有编辑锁。
普通写入的检查与写入之间仍有竞争窗口，不承诺跨进程原子比较更新。
显式配置 `enable_conditional_writes=True` 的调用仍要求后端支持条件写，否则失败且不执行写入。
支持条件写的后端继续使用 SHA 校验，版本冲突不得覆盖其他写入者的内容。

## 数据结构

### SessionTaskRow（session 工具行）

| 字段 | 语义 |
|---|---|
| `task_id` | controller 任务 id（`SESSION_SPAWN_TASK_TYPE`） |
| `status` | 行状态（进行中 / 完成 / 取消） |
| `session_id` / `command` | spawn 会话标识与命令载荷 |



### TaskPlan / TodoItem（`schema/task.py`）

| 字段 | 语义 |
|---|---|
| `id` / `content` / `activeForm` / `description` | 任务标识与描述 |
| `status: TodoStatus` | 四态（`PENDING` / `IN_PROGRESS` / `COMPLETED` / `CANCELLED`） |
| `depends_on: List[str]` | 前置任务 id（task 图） |
| `result_summary` / `meta_data` | 结果 / 附加 |
| `selected_model_id` | 单任务模型选择（model_selection 语义见 S_11 关联） |

`TodoStatus` 是任务状态的唯一枚举；`STATUS_ICONS` 提供展示图标。

### 工具分组 → 装载点

| 组 | 装载途径 | 门控 |
|---|---|---|
| web | `create_web_tools` | `is_free/paid_search_enabled()` |
| vision / audio | `create_vision_tools` / `create_audio_tools` | vision/audio config 完整 |
| todo / task | `TodoWriteTool` / `create_task_tool` | — |
| goal | rail（`TaskCompletionRail` init 注册） | goal 启用 |
| session | `build_session_tools` | session 工具启用 |
| subagent | `SubagentRail` init 注册 | `enable_subagent_runtime` |
| worktree | `EnterWorktreeTool` / `ExitWorktreeTool` | worktree 配置 |

## Browser 页面与动作协作

- 定向 Interactive Probe 从同一个 registry 返回本次匹配的有效 target，保持匹配顺序；
  不能拿全页前 20 个控件替代。全页摘要继续优先搜索框；无有效命中返回诊断并允许原生局部 AX 回退。
- Browser Rail 的 snapshot 请求始终返回可读内容（忽略 filename 落盘选项）；大结果沿用任务内
  recall，不添加任意文件读取能力。非 Browser Rail 的 MCP 调用不受此归一化影响。
- 当前 tab 的 URL/title 成对解析，URL 变化而 title 未知时清空旧 title。目的页证据必须关联本次
  结果选择/导航，不因“不是搜索页”就认证首页为目标详情，也不把目的页推荐卡标题当页面标题。
- MCP Result 区先统一解码，再投影字段；支持数组/字符串和嵌套包装，不从执行脚本中挖 JSON。
  成功导航记录 requested/landed 关系；同页 URL 规范化不清标题，路由参数与 fragment 仍保留。
- Batch URL 等待限定动作来源页或动作后新开的关联页，不扫描任意旧 tab。切换后同步 MCP 活动页；
  歧义不猜选，不重放成功动作。保留 Chrome/Profile/Cookie。
- Card 质量分只用于挑选容器；主区域确定后按渲染/列表顺序输出。区域歧义、关键词过滤或
  滚动视口不确认全局序号时返回 `order_known=false`，不伪造 `result_index`。
- 作者排除操作按钮，计数只读取局部字段，日期不填入评论数；分段整数/小数价格需拼接。
  可执行 URL、selector 不按展示文本截断；同实体详情纠错沿用现有 evidence/provenance。
- 离屏可滚动控件与禁用/遮挡分别诊断；不使用强制点击绕过真实不可操作状态。无有效 target 时返回
  有限局部片段。价格读取保留 DOM 文本节点边界，折扣不并入金额。导航/筛选组不占结果卡片窗口。
- `observed_count` 是本次 Probe 观察到的自然条目数，不以排名是否已知归零；诊断的 ranked_count
  单独表达可排序条目。工具返回本次注册卡片，PageState 仍保持原有小窗口，投影原文进入任务内 recall。
- 原生 Playwright 负责单动作与 AX；Probe 补充结构化区域/字段；Batch 负责确定多步骤。
  有明确前置排序 target 的缺参等待可一次修复；不猜歧义目标，不重放已成功点击。
- 定向 evaluate 可用简短 `fields: {author: {value, selector, raw_text}}`，不强制每轮进度 JSON。
  简单问答可直接搜索 URL 并读顶部答案卡，标注来源，不把 AI 答案伪装成自然结果排名。
- 导航、广告、AI 答案与主结果分开分类；分类原因保留在紧凑卡片中，站点规则在 site profile。
  `is_ad=true/ad_status=ad` 表示有广告标记；未识别到时 `ad_status=unknown`，不是非广告证明。
  时长 scope 区分 current_part/collection/unknown，酒店星级不填住客评分，既有报价口径仍保留。
- Cards/native/evaluate 共用已有 sourced observation 路径。evaluate 的有序列表按实际有效记录计数，
  不采信单独 count 值。空查找标记 observation_status=not_observed，不等于证明字段不存在；
  带依据的 missing/unknown 保留，后续同实体正证据可纠正早先空结果。
  `value=null`、空数组和仅有 selector 的字段包装也属于未命中，字典的字符串表示不是缺失依据。
  未命中的详情查找不能覆盖已有值，也不能阻止后续真实观察修正；短的非空原生文本不以长度判无效。

## 与其它 spec 的关系

- 工具进出 `ability_manager`、card 身份校验 —— `S_02` / `S_04`。
- 权限生效（`PermissionInterruptRail` / `PermissionEngine`）—— `S_08`。
- 子代理工具（spawn/wait/send_input/close/resume）消费 `subagent_runtime` —— `S_10`。
- 任务计划模型（`TaskPlan` / `TodoItem` / `TodoStatus`）—— 本 spec（`schema/task.py`）。
- goal 工具接 `GoalManager` —— `S_11`；LSP 工具接 `lsp/` —— `S_14`。
- 工具描述的文本归属 `prompts/tools/` —— `S_06`。


## 任务级 Web 配置

WebFreeSearchTool、WebPaidSearchTool、WebFetchWebpageTool 可在构造时接收
`proxy_url`；该值优先于 WEB_PROXY_URL / FREE_SEARCH_PROXY_URL，不修改进程环境。
未提供时保留既有环境代理与 NO_PROXY 行为。代理认证由 HTTP transport 处理。

FreeSearch 和 Fetch 可接收 `allowed_domains`，按主机名与子域匹配过滤来源；
FreeSearch 另接受 `enabled_engines`，用于单个任务选择后端，避免修改全局开关。
国内学术域范围下使用百度学术、百度网页、知网、万方入口，并过滤返回来源。
Fetch 在受限来源模式下禁用 jina reader 回退。

域名过滤检查请求入口和返回结果；HTTP 自动重定向仍可能访问域外主机，
因此该设置不是网络访问隔离边界。严格访问隔离应由网络层实施。

决策与限制见 [F_01_task-scoped-web-research](../../feature-impl/F_20260908_task-scoped-web-research.md)。

### Web 检索质量与预算

- `free_search.provider` 为 `auto` / `bing` / `duckduckgo`，显式来源不能跳过启用开关或来源作用域。
  免费引擎为 DuckDuckGo（含 reader 入口）与 Bing；不得自动调用付费工具。
  已移除的来源不能通过遗留环境变量或任务级 `enabled_engines` 重新启用；未知 provider 明确报错且不发网络请求。
- Bing 的主市场由 `FREE_SEARCH_BING_MARKET` 配置（默认 `en-US`），不再按查询是否含 CJK 选择市场。
  当前支持 `en-US` / `zh-CN` 两种市场配置，查询和按查询语言生成的 Accept-Language 保持不变。
  `FREE_SEARCH_BING_FALLBACK_MARKET` 缺省选择另一市场，`none` 禁用备用；相同市场去重，非法配置明确失败。
  每次搜索仅在原始候选非空且筛选后全不合格时切换一次备用市场；成功、uncertain、空结果、访问限制和传输异常不触发。
  主市场请求调用一次既有 `reserve_search("bing")`；一次备用市场属于同一次逻辑搜索，不额外扣次数。
  每次市场请求都检查剩余时间；主请求未获得额度时不能执行备用请求，不退还已用额度。
  默认每源 2 次允许最多 2 次 Bing 逻辑搜索（各至多 2 个市场请求），后续改词须重新取得额度。
  两次候选仍不合格时明确失败；仅 `provider=auto` 可继续其他已启用来源。预算拒绝优先报告 `budget_exhausted`。
  调试文件按市场区分响应、候选和拒绝原因，不能覆盖第一份证据。
- 候选先做 URL、去重、搜索导航与域范围检查；不再使用主题别名、领域意图词或特定 query 规则判断语义。
  URL 检查必须显式校验 hostname 与延迟解析的 port；畸形 IPv6、非法 netloc 或端口只拒绝当前目标，
  不得中断整批解码、结构筛选和评估。评估 source 去除 userinfo/query/fragment，保留合法端口和 IPv6 方括号；
  直接评估非法 URL 时 source 为空，不能回退为可能含凭据的原文，也不拖累同批其它候选。
  每页最多 30 条有效候选通过当前 callback agent 的 `get_llm()` 批量评估；显式构造参数 `model` 用于
  无 Agent 上下文的调用。模型在每次 invoke 解析，工具实例不缓存其他会话或热切换前的模型。
  `WebResearchBudgetRail` 在 invocation 内保留原始任务，评估输入为原任务、当前查询和有界候选摘要，
  不携带主对话历史、不提供工具。URL query/fragment/userinfo 不作为评估输入。
  返回完整、不重复的整数候选 ID、`relevant/uncertain/rejected` 和短理由；JSON/schema/ID 不合法时整批失败，
  不能让模型增加候选、URL、预算或执行操作。排序在相关性分组内采用模型返回顺序。
  `FREE_SEARCH_ASSESSMENT_TIMEOUT_SECONDS` 默认 15 秒，限制为 1-60 秒，且受既有检索总时限约束。
  评估单次调用通过 SDK 能力映射优先关闭思考；不可关闭时选 minimal/low，没有可用档位时保持 auto。
  不修改主 Agent 配置；输出上限随候选数限制在 4096-8192 tokens。finish_reason 表示长度截断时
  返回 `assessment_output_truncated`，即使残留文本看似 JSON 也不采信为完整评估。
  不增加评估层重试；取消向上传播。诊断记录评估状态、耗时、逐条理由，不持久化原始模型错误中的凭据。
  无模型、超时或无效输出返回 `Assessment status: unavailable`，按原来源顺序保留至 `max_results` 条
  通过结构检查的 uncertain 未核验线索，不输出推荐抓取排名；提醒比较全部线索而非抓取全部候选。
  不宣称 `ok/low_relevance`，不因为评估故障追加市场或引擎请求。调用方未提供模型时不会隐式创建新客户端。
  正常评估的 uncertain 同样限量两条；相关候选不是事实验证，时效、数值与证据充分性仍需正文核验。
  只有候选明确全被拒绝才触发已有低相关回退；数量、来源、市场与 fetch 预算保持不变。
- 固定语料 benchmark 复用同一结构预筛选并保留原候选 ID；判定来源由预筛选成员集合与模型结果记录，
  不能从模型自由文本 reason 猜测。`classification_accuracy` 与兼容字段 `assessed_accuracy` 仅以成功模型判定为
  分母，`false_rejection` 也只统计该集合；结构拒绝、评估不可用单独计数，不能伪装成模型判断。
  `relevant_retention` / `selected_count` 仍表示整条筛选流水线；数量上限导致未选中不算模型误拒绝。
  无成功判定时准确率沿用 0，同时 `assessed_candidates=0`，不代表模型实际答错全部候选。
- Jina Reader 的 DDG Markdown 通过 Markdown 解析器按结果块绑定标题、链接及摘要，不能将正文链接视为独立标题或跨块串摘要。
  `FREE_SEARCH_DEBUG` 开启时记录请求/最终 URL、响应状态和有截断标志的原文摘要、过滤前候选，以及每条拒绝/降权/限额原因。
  默认关闭，不记录认证头或代理凭据；调试数据包含查询与页面内容，应按运行数据保存而不是提交源码。
  验证码与访问限制必须返回 `blocked`，不能换同源入口绕过验证。
- `WebFreeSearchTool._on_search_results(rows)` 是宿主子类的成功候选扩展点，仅在质量过滤后且非空时调用，
  先于文本渲染；宿主可记录来源，不应复制 SDK 网络、策略与渲染实现。该记录不是事实真实性证明。
- Fetch 对 HTTP 200 也执行内容检查；验证码、WAF、401/403/407/429/499 返回 `blocked`，
  空正文返回 `empty`，动态空壳返回 `dynamic_shell`。只对无访问限制的公开 JS 空壳尝试一次 reader，
  并检查 reader 是否仍是空内容或验证码。受限域名模式不走 reader。
  直接响应同时检查原文与 HTML 提取后文本；reader 在剥离元数据后再次检查正文，防止包装后的 WAF 被报为成功。
  MIME 或文件头识别的 PDF/二进制响应返回 `unsupported_content`，不返回原始二进制作为证据，
  不自动调用 reader 或下载工具；PDF 正文解析仍需合适的文档工具。正常 HTML/JSON 中提及 PDF/WAF 不据此拒绝。
- 正文保留绝对 HTTP(S) 链接、表格行列、定义列表及 `[missing]` 空值，不能从相邻字段推测未知值。
  HTTP transport 单响应头字段上限 64 KiB；环境代理重试与 reader 回退不重置剩余超时。
- 可选 `WebResearchBudgetRail` 在 `before_invoke` 创建独立预算，通过 `RunContext.extra` 传入 DeepAgent
  内层各轮；`before_model_call` 为直接内层调用补齐预算。AbilityManager 对 `extra` 的浅拷贝让并行工具
  引用同一预算对象。工具实例不持有跨会话计数；每次新 invocation 重建预算，原始调用方 RunContext 不被修改。
- 默认每来源 2 次、最多 2 个来源、3 次 fetch、首次检索起 90 秒，分别由 `WEB_RESEARCH_SEARCHES_PER_ENGINE`、
  `WEB_RESEARCH_MAX_ENGINES`、`WEB_RESEARCH_MAX_FETCHES`、`WEB_RESEARCH_TIMEOUT_SECONDS` 配置。
  DDG 和 DDG reader 共用计数；计数在 await 前预留，耗尽返回 `budget_exhausted`，不再请求网络。
  缺少 Rail 时，仅单次 free-search 回退有局部预算，不保证多次直接调用共享上限。
- 该策略不替代用户授权，不管理付费/浏览器/自定义 MCP，不保证整个多智能体团队或长期会话的总配额，
  也不强制终止 LLM 推理。证据充分可停止，缺失证据应说明，不再强制抓取两页。

回归：`tests/unit_tests/harness/tools/web/test_web_retrieval_quality.py`、`test_web_tools_v2.py`。

## Jev 分段交接补充（F_08，2026-09-23）

同一任务的评估总预算、回退作用域、可执行状态指纹和执行记录保存在 session phase state；
focused resume / 模型重建不重置预算或 deadline。软回退只在意图或可执行状态实质变化后
重新准入，时间、capture_id、target_id 更新本身不构成恢复条件。FINISH 留在现有 LLM
收尾协议；任何失败（含认证、计费、配置与协议错误）只回退当前可执行状态段，状态变化后重新询问 Jev（F_15）。
browser_page_action 是参数封闭的运行时辅助工具，提供显式 URL 导航、返回和有界滚动；
与 Batch 一样先经过权限钩子，再检查实际参数、任务、页面与 DOM document，且验证底层
capability。工具成功回执与执行后观察分开记录；不能自动重放结果不明的操作。


### September 24 shared observation and Jev coverage (F_12)

Control capability facts belong to the shared Runtime regardless of model mode.
Exact AX targets can be enriched with bounded fixed DOM reads before journal preparation.
Cross-read sort/card proofs require the same query, source, page, generation and
interaction revision; potentially mutating actions invalidate that association.
Reads and explicit verification share the task deadline, without a separate recovery
allowance (F_17). Resolving one effect cannot erase another effect's uncertainty.
Jev may select registered fixed probes and source-grounded first-result navigation,
with the same task, permission, argument and late page/node guards as other actions.
Separately quoted sort labels do not make an otherwise unique search literal ambiguous.
No alternate executor, model-generated proof or new browser lock is introduced.


### September 25 local decision loop (F_13)

Observed labels have one normalization. Action-result and automatic observation
share an interaction revision; independent later changes invalidate it. Navigation
proof binds a selected result to the actual landing page, including popup batches.
Browser tools execute serially through the existing scheduler. Semantic progress is
advisory; recovery does not need a runtime-approved trial or semantic proof (F_17).
Client first/idle chunk waits and tool timeouts are bounded by the shared task deadline; hybrid adds no whole-stream cap (F_25).

Jev selects operation and its scoped target in a single multi-head request. Closed
fixed reads and known local UI remain available during unknown-effect recovery;
unverified business effects never certify completion or authorize replay.
Bindings, receipts, milestones and observations reuse the existing phase, journal
and PageState. No additional workflow manager or alternate executor is introduced.
### September 29 Jev decision context (F_15)

A target that failed twice (Jev, LLM or no observable progress) is retired for the parent
query across subagent runs, url, intent and re-render changes, and re-admitted when it later
succeeds. Jev's request includes the LLM's last six browser steps with per-step outcomes and
navigation destinations (host and path only), covered controls with the element covering them
(information only, never targets), structured target options with observed control state, and
flags for truncated page text and unread result cards. Search terms and quoted values come from
the user's unwrapped request (either host envelope prefix), limited to those the current intent
names. FINISH always hands back to the LLM, including when adapter fields are missing (F_17). Any Jev failure hands back
only the current observed state. Payload and pick logs are opt-in because they carry task text.

### September 29 lean guard trial (F_16)

The strict/lean trial has been superseded by F_17; the environment switch no longer changes
execution truth. Cart actions need no mandatory baseline. A primitive whose executor log
proves it timed out before performing the action is recorded as not dispatched. Explicit
executed=true, performed actions, absent/truncated logs and arbitrary scripts remain uncertain
on failure. Task typing still recognises buying and booking wording.


## Browser 执行回执与局部连续性（F_18，2026-10-08）

目标 preflight 通过只表示可尝试，不能写 executed=true。执行调用中未获 ACK 为 unknown；
完整 Playwright Call log（先移除 ANSI 样式）证明未发送时，compact/primitive 共用 journal
归类为未派发。复合输入已有动作的执行事实不能被后续等待错误抹掉；外层不再重放未知点击。

本地 offload recall 不推进页面版本。同页、同版本、同范围卡片读取可在短观察窗口复用，
导航、潜在写入、等待或新观察变化使缓存失效。任意脚本保持潜在写入边界。进展指纹只比较
内容与可执行状态，不把调用历史、观察元数据和卡片重新有效算成进展；新读取记 new_observation。

Jev 候选避免重交页面已经观察到的同一搜索，默认把回到已访问标签页留给 LLM 恢复；新标签仍
可选。同对象已 ACK 的业务动作由共享 journal 排除自动重放，不新增业务成功证明。新对象、
已执行的新输入/选择、显式新局部目标可表达后续工作；固定读取和其他局部动作继续开放。
LLM/Jev 共享 local_context，复杂目标复用可选 objective/绑定；普通查询无需额外阶段调用。

详见 [F_18](../../feature-impl/F_20261008_browser-receipts-and-local-continuity.md)。

## Browser 默认观察与结果交接（F_19，当前契约）

默认任务不再从自然语言生成字段、数量、比较槽，不维护对应 acceptance/coverage 认证路径。
已保存的 inferred 状态在加载/续跑时退出该路径，保留原始观察、journal、局部目标与期限。
外部明确提供 requirements_source=explicit 的输出契约继续按既有字段形态检查，不能扩张为业务认证。
当前搜索 URL、未映射字段和推断缺失不自动改写完成状态，也不自动创建修复调用。
浏览器任务的查找、派发与恢复遵守以下规则。

- 同一父会话内，显式 `resume_task_id` 精确指定原任务。未传 ID 时，同一轮内仅复用首尾去空白后描述相同的记录。
  已完成任务重复调用返回已有结果，可重试的未完成任务可按原规则续跑。改写修复指令时须传原 ID。
- 工具调用缺少 `invocation_id` 时，使用 `SubagentRail.before_invoke` 设置的父轮次标识。
  直接调用 SDK 且两者均缺失时，同一父会话内的无轮次调用共用写入保护范围，仍按描述分别查找任务。
- 不同描述的新任务独立计算预算和恢复次数。旧任务超时、不可重试或用尽次数不影响新任务。超时预估和实际派发
  必须选中同一任务，所有任务均受父层截止时间限制。原任务续跑仍共享最初的期限，最多一次。
- 同轮存在业务写入、未决副作用或待验证的派发时，拒绝新任务并报告 `browser_write_requires_reconciliation`，
  不自动续跑旧任务。仅有 `impact=unknown` 不证明写入。操作类型未分类与派发结果不确定需分开判断。
- 原生 `browser_tabs` 的开关标签操作记作 `local_ui`。即使派发后未收到确认，仍保留原始派发状态，
  不将单纯标签操作计入未决写入。旧回执需同时匹配原生工具和单个标签步骤。业务效果和待核查标志优先。
  任意 `browser_evaluate` 脚本可能写入，不能靠工具名或调用方自报只读解除未决写入保护。
- 仅在原任务允许显式恢复时提示使用原 ID 只读核查。最后 15 秒只允许生成摘要，不能执行写入核查。
  此时或原期限、父期限、恢复次数、终态已不允许核查时，报告实际限制和不确定的执行结果，停止提示重试。
  父层的恢复次数约束子层的重试建议。返回给模型的建议不得改写原始执行事实。
- 同一进程内，父会话同时最多执行一个浏览器委派。重建工具、换轮或没有调用 ID 时也遵守该限制。
  旧检查点中的 `running` 记录本身不占用浏览器。原委派已中断时保留已有事实并拒绝重放，
  其他独立任务仍需通过写入风险检查。保存结果时仅更新当前任务，避免覆盖其他任务的新状态。

统一终态携带 worker 判断、执行回执、来源观察和 summary；字段诊断不替代原文。阻断列表不是完备枚举，
为空不能证明没有页面障碍。父层与 resume 保留同一结果；模型渲染只展示一次结果，避免三份重复投影。
常用等待使用已有目标/文本/URL 条件；缺目标仍拒绝，旧目标校验、串行派发、权限和真实未知效果保护保留。
本节取代 F_17 中继续默认维护 inferred 诊断和语义反证的部分，详见 [F_19](../../feature-impl/F_20261008_browser-observation-first-results.md)。

### October 9 decision observation handoff (F_21)

Fixed-reader optional observation uses executor-supported Page APIs, not assumed Node VM
globals. Capture failure preserves the primary tool receipt and carries a specific diagnostic.
Missing compact decision data permits one bounded existing metadata reconciliation, without
full AX capture or primary-action replay. Valid cached observations remain shared.

Jev operation criteria summarize legal targets/values directly; independent target questions
do not depend on another head's criteria or result. Both heads remain one request. The
optional phase objective/bindings are the LLM's local handoff, never mandatory per action.
Initial tabs and scoped reader content use existing task/cache state to avoid stale destinations
and repeat reads caused only by unrelated control observations. Same-query ACK search
submits are retired locally; LLM recovery, new bindings and changed scope remain possible.

See [F_21](../../feature-impl/F_20261013_browser-decision-observation-handoff.md) for compatibility and tests.


### Browser receipt and current binding consistency (2026-10-09)

Failed read/wait steps retain their errors and conditions but aggregate as partial with
previous ACKs intact. Only uncertain mutations propagate dispatched_unknown; a failed
text wait is not observed feedback. Probe source checks prefer the current shared page
binding to historical phase URLs and synchronize rejection body/metadata before policy
or evidence processing. Navigation-only target errors preserve the target capability and
observed URL; multi-step popup intent is never silently rewritten. Common model-facing
waits are reduced while controller compatibility and required target checks remain. A
read binding lost after a batch action permits one bounded existing observation refresh,
without action replay or guessed rebinding. See F_22.


### Browser reader admission and stale observation recovery (F_23, 2026-10-09)

A successful fixed read is reusable work, not an invitation to sample again. The existing
policy receipts retain its scope: page/document, query/range, object and local intent/bindings (F_25). Text-content changes alone do not re-admit that same read or reset
its retry key. ACKed concrete interactions, changed relevant state, document/range or explicit local intent permit new reads.
Unrelated revisions, arbitrary scripts and failed dispatches do not erase read history (F_25). Arbitrary evaluate remains potentially mutating.
Raw observations stay available to LLM; historical text never becomes a fresh target.

A definite stale page/node/target rejection invalidates the existing decision snapshot
and post-action cache. Its unexecuted receipt triggers one bounded compact metadata/probe
repair via the normal context lifecycle. No action is replayed or rebound. Failed repair
returns to LLM with an empty decision observation and concrete diagnostic; an ordinary
button failure does not invalidate the whole observation.

FINISH hands judgment to LLM without requiring phase conditions. Optional set requires
op/objective; verify-only fields and noncurrent targets remain rejected with correction
guidance. Batch and page-action examples use their respective schemas. Completion means
the user's authorized endpoint, not subsequent work the user reserved for themselves.
Parent delegation preserves the endpoint and constraints without inventing comparisons
or repeat verification. Recommendation regions and nearby control text are source facts,
not business proof or new action gates.

### Browser dispatch facts and local recovery (F_24, 2026-10-12)

Complete executor strict-resolution errors before dispatch share the journal's undispatched
classification; explicit execution and incomplete logs never lose unknown-effect protection.
PageState stale errors carry a stable code and category. Unexecuted stale steps, including
those after an ACK in a partial batch, invalidate the shared observation and request the
existing bounded repair without undoing the ACK or replaying an action.

Late guards retain their predicates and expose only mismatch categories. Existing policy
receipts scope repeated stale-binding recovery to the operation/object; after two rejections
one LLM recovery turn is requested. Scoped LLM recovery, successful object action or a new binding re-admits it,
with guards still mandatory. Other controls and readers remain available. Navigation
repetition feedback uses recent actions and observed page identity, without blocking tools.


### Executor facts and model deadline ownership (F_25, 2026-10-12)

The native targeting executor's exact selector-zero-match envelope is undispatched;
script errors and explicit execution remain uncertain. Client first/idle waits keep their
diagnostic stages. Hybrid wraps only the shared task deadline, not an extra total/idle
limit. Near deadline, the existing tool-disabled synthesis/force-finish path preserves
facts; it does not manufacture a 0.1-second provider request. Error receipts distinguish
runtime task exhaustion, client waits, local limits, unknown timeouts and upstream errors.


### Scoped reader work and local capabilities (F_25, 2026-10-12)

Observed navigation has full-URL identity scoped to its source document and local objective.
Late link/order checks rerun the original bounded probe recipe and selector provenance on
live DOM. Repeated invalidations use existing receipts and a single local LLM handoff.
Historical card/text content remains interpretable after target invalidation; stale content
never grants a fresh executable binding. Automatic read identity excludes generic revision
and content hashes. Concrete ACK interactions can reopen a range; repeated no-progress
backoff survives unrelated captures/evaluate. LLM direct reads need no justification schema.

The same one-request action/target menu offers capped full-page or current-viewport cards,
bound extract_text/extract_value, observed links, number/date inputs and purpose-bound keys.
Readonly current-value reads retain document/node/signature checks but ignore old values and
unrelated form state; mutations retain full guards. Row text helps discover named controls,
never infers an unlabeled icon's business meaning. Observed links cannot evade local object
constraints. Both providers use the existing client schema and ordinary serial tool rails.

Use action receipts/current observations before conditional waits. Retain per-step ACKs
after failed waits and never replay to repair a read. Parent and worker preserve user
budget, dates, object and stopping point; optional phase fields are handoff, not proof.

## TaskTool cua 委派与续跑（F_21，当前契约）

- **委派上限可配**：task_tool 卡片的 `call_timeout` 取 `resolve_subagent_task_timeout_s()`：
  环境变量 `OPENJIUWEN_SUBAGENT_TASK_TIMEOUT_S` 为正数时用它，否则用 `DEFAULT_SUBAGENT_TASK_TIMEOUT_S`
  （720 秒）；非法值记 warning 后回退默认。配置 `subagent_timeouts[类型].task_timeout_s` 时，
  本次委派采用该类型的预算，单位为秒；显式 None 采用 3600 秒兜底，正数不按此兜底值截短。
- **显式续跑类型**：`browser_agent` 与 `cua_agent` 都非 sticky（`S_16`），只有它们接受
  `resume_task_id`；值必须以 `{parent_session_id}_sub_{subagent_type}_` 开头，否则拒绝。其他类型
  传入 `resume_task_id` 报 `TOOL_TASK_TOOL_INVOKED`。
- **结果映射**：cua_agent 的返回 data 总带 `resume_task_id`。子代理结果中存在
  `cua_result`（`CuaProgressRail` 写入，`S_18`）时，另带 `cua_result`、`retryable`
  （`status != "completed"`）和 `resume_context`（`status` / `blockers` / `current_window` /
  `recommended_recovery` / `resume_count`）。`resume_context` 按 sub_session_id 存入父 session
  state `__cua_delegation_state__`。
- **超时可续跑**：cua 委派在 `max(上限 - 20, 上限 × 0.5)` 秒时由 TaskTool 自行取消，先于
  AbilityManager 的硬超时。取消后返回 `success=True` 的 ToolOutput：`status="timeout"`、
  `retryable=True`、`resume_context.last_action_confirmed=False`，并说明取消时正在执行的动作可能
  已生效但未记录。不抛超时错误，已完成的步骤不丢失。
- **聚焦续跑**：带 `resume_task_id` 的 cua 调用，若父 session 中有该子会话的记录，任务描述改写为
  「上次状态 / 最后窗口 / blockers / 恢复提示 + Remaining task」。上次为 `timeout` 时要求先
  重新快照并确认中断的动作是否已生效，再决定是否重做；无记录时描述原样传递。续跑时子代理输入带
  `run.context.extra = {"cua_resume": True, "resume_task_id": ...}`。
- `SubagentRail` 给 cua_agent 的工具摘要为 `list_apps, list_windows, get_window_state, click,
  type_text, press_key, hotkey, scroll, launch_app`；task_tool 提示词说明 cua 超时后用同一
  `resume_task_id` 续跑、只描述剩余部分。

## cua 桌面工具（`tools/cua/`，F_21，当前契约）

- **工具集**：`desktop_tools.build_cua_desktop_tools(desktop, names)` 构建 cua 桌面工具，名字为裸名
  （`list_windows`、`list_apps`、`get_window_state`、`zoom`、`get_screen_size`、
  `get_cursor_position`、`click`、`double_click`、`right_click`、`move_cursor`、`drag`、`scroll`、
  `type_text`、`press_key`、`hotkey`、`launch_app`、`bring_to_front`、`kill_app`），卡片 id 为
  `tool.cua.<name>`；`names` 之外的工具不构建。同一个 `CuaDesktop` 在这些工具间共享后端与 zoom 原点。
  工具实例按代理 card id 限定注册（`<name>_<owner_id>`），不同代理的同名工具互不覆盖。
- **感知与坐标**：只有截图。`get_window_state(pid, window_id)` 先把窗口置前，再截取该窗口边界，
  以 `data["multimodal"]` 图像项返回（`type="image"`、PNG data URL）。带 `pid` 的指针类工具，其
  `x,y` 是该窗口最新截图中的像素（左上角为原点），先把窗口置前再换算为屏幕坐标；无法置前时返回 ❌
  且不发送任何输入。不带 `pid` 时 `x,y` 为屏幕绝对坐标。`from_zoom=true` 时 `x,y` 是该 pid 最近一次
  `zoom` 图像中的像素。
- **结果文本**：动作成功的回复以 `✅` 开头；不能执行时返回 `ToolOutput(success=False)`，`error`
  以 `❌` 开头。后端抛出的任何异常都转成 ❌ 回复。cua rails 只读这段文本（`S_18`）。
- **后端**：`backend.create_desktop_backend()` 在 Windows 返回 `WindowsBackend`（ctypes Win32 +
  pyautogui），在 Linux 返回 `X11Backend`（python-xlib + EWMH + pyautogui，需要 `DISPLAY`），其他平台
  抛 `COMPONENT_TOOL_INIT_FAILED`。后端在第一次工具调用时才构建，pyautogui 在构建时才导入，所以构建
  工具与导入模块都不触碰显示器。输入始终是前台真实输入；所有阻塞调用经 `asyncio.to_thread` 执行。
- **依赖**：`cua` extra（`pyautogui`、`psutil`；Windows 上 `pygetwindow`，Linux 上 `python-xlib`）。

### Browser fact handoff and recovery (F_26, 2026-10-14)

Every interrupted browser invocation preserves the shared execution journal, current page
and bounded source observations. Failure classification controls recovery separately from
fact projection. Wrapped transport errors can resume within existing task deadline/count
limits; exhausted repeated-output recovery and fatal errors retain facts without starting
another retry layer. Pending anomaly-rail retries keep their ownership. Neither an ACK nor
an unknown write is replayed automatically. Resume denial describes this query's constraint,
not global backend availability.

An unknown exception escaping browser subagent execution is a tool failure, even when
the retained task facts describe partial progress. TaskTool returns `success=False` with
`browser_execution_error`, preserves the same observations/journal in data and query state,
and includes the failure flag and error in its model-facing renderer. It logs the exception
traceback and does not grant another resume. Classified model/transport interruptions keep
their existing structured partial-result and bounded recovery semantics; cancellation still
propagates. Fact retention and tool success are separate decisions.
This failure flag is assigned at the caught-exception boundary. A normally returned,
runtime-finalized partial/blocked result remains successful delivery of that result;
its terminal-reason label alone must not be treated as an escaping TaskTool exception.

Terminal source excerpts deduplicate retained records and cover source/scope diversity
within the existing size limit. They retain raw recall references and source region; absence
from an excerpt is not proof of missing work. Historical observations never grant live
target bindings. Inspecting a candidate and selecting it for mutation are distinct local
intents: the LLM uses existing optional phase operations/object bindings at that transition.
No per-action phase requirement or runtime business certification is added.

Existing browser LLM timing events expose first/last frame, productive-frame and output
counts (no reasoning text). Client first/idle waits and the shared task deadline retain
timeout ownership. URL literals handle prose delimiters without site rules or ASCII-only
host restrictions. Parent delegation preserves exact inequalities and the user endpoint;
focused recovery consumes retained/current observations before considering another action.


### Local binding lifecycle and reader decisions (F_27, 2026-10-14)

The existing phase contract records a pending local handoff when its bound document changes
or an acknowledged LLM control action leaves its target scope. It offers one interpretation
turn; the previous objective and values cease being the current instruction. Pending handoff
keeps the explicit operation ceiling and allows fixed reads/viewport reveal, without
rebinding old identities or releasing unknown-impact writes. Fresh LLM set replaces the
fragment immediately; missing controls in a partial observation alone do not expire it.

Optional read_queries carries at most six LLM-resolved literals for fixed find/control probes.
Queries are not writable values or selectors. Existing PageState/receipt scopes suppress
successful same-scope reads; explicit LLM reads and new document/scope/intent remain possible.
Fixed reader heads describe reading ranges, parameters and returned facts. Provider schemas,
single-request independent heads, both confidence thresholds and dispatch guards are unchanged.
Observed clickable ARIA checkbox/switch controls with matching explicit checked state expose
an existing click action; native checkbox inputs keep set_checked. Rechecking checked state
before dispatch and the current operation/object scope remain required.
See F_27 for replay boundaries and validation results.


### Browser source and local continuity (F_28, 2026-10-16)

1. Source history remains bounded at 20 retained records. Substantive source groups precede
   metadata-only groups; latest broad content precedes local find/diagnostic records within
   a source. The parent receives all deduplicated retained observations, not a second six-item
   selection (F_29). Source text retains up to 12,000 characters per record; the parent text
   budget is 96,000 characters shared across records, with lengths and truncation flags.
   Sources, read scopes and recall handles survive text clipping. `read_scope` describes the
   operation and optional query/target/viewport;
   `observation_scope` still describes the observed page generation/revision. Repeated reads
   refresh existing references, never live node permissions. Neither selection nor omission
   certifies business completion or missing work.
2. Output validation applies only to a successfully returned model attempt. Core's after
   callback also runs on exceptions: those attempts remain owned by the existing exception/
   retry path, without force-finishing an approved retry (F_29).
   A normal model answer requires non-empty worker output; the legacy explicit progress-tool
   path can return actual extracted values, never passive page metadata. Empty model endings use the
   existing shared-fact interruption result, with model_output_incomplete for length and
   model_output_empty otherwise. Retain ACKs and original observations; recovery stays under
   existing deadline/count constraints and never automatically replays a browser write.
3. Objective-only and bound phases share an observed document/route scope. On scope change,
   use the existing one-time local handoff; pending scope allows fixed readers and allowed
   scrolling, not arbitrary local UI. Same-document query/filter changes alone do not
   expire the objective. LLM set supplies the replacement intent and exact objects.
   Complete browser task snapshots use phase_contract.save with explicit Session-key
   replacement. Omitted old handoff/recovery fields must not survive recursive merge.
   This synchronous save affects only the browser-owned state key, never sibling state.
4. Existing local receipts can retire a particular navigation undone by an acknowledged
   LLM return, or a repeated identical scroll round trip. This is candidate-level avoidance,
   not a global quota or a business progress claim. New intent/document/layout and explicit
   LLM recovery remain available; fixed readers are not suppressed by navigation detours.
5. An explicit phase binding may use a current-registry target observed in the same document
   and interaction revision even when a bounded generic snapshot omits it. Only selected
   exact identities supplement the Jev menu. Historical IDs, missing identity and changed
   generations remain refusals; dispatch validation is unchanged.
6. Page-operation argument-shape errors expose missing/unexpected/required fields and an
   example with executed=false. A select_tab example is not an index/URL binding: use tabs.
   Unknown dispatched effects keep their original reconciliation semantics.

7. Targetless URL navigation validates the current page/document, arguments and any observed
   link/order provenance, but does not depend on unchanged viewport/scroll geometry. Node
   actions retain their exact node and actionability checks. See F_29 for lifecycle regressions.

### Browser dispatch contract compatibility (F30)

- Primitive batch steps preserve the native executor's exact preflight rejection as
  executed=false. Failure after action dispatch remains unknown; arbitrary script text
  cannot impersonate a native target-resolution receipt.
- Closed page operations use the permission/registered-tool intersection of the current
  runtime. Fixed observations require their compact transport; short waits are local.
  Native capability resolution precedes dispatch marking, with an explicit unavailable
  capability reason. Menus and direct page tools consume the same capability calculation.
- Jev unknown/business-effect actions require an active exact target and operation
  binding; broad objectives or merely opening a candidate do not grant that binding.
  Fixed reads/local UI do not acquire a per-step phase requirement. Binding eligibility
  diagnostics describe missing facts rather than overriding freshness or actionability.

### Optional browser handoff and receipt diagnostics (2026-10-29)

- The model-facing `browser_phase` card advertises only set/verify, objective,
  target_ids, allowed_operations, bound_values and read_queries. The existing
  full schema still validates explicit legacy conditions/phase_version/inspect_cart;
  hiding advanced fields does not relax them or turn conditions into requirements.
- Two consecutive completed, rejected-before-dispatch phase rounds omit this optional
  tool from the next model request and instruct ordinary-tool recovery. Varying invalid
  arguments does not evade this check. A normal tool round, successful phase, new user
  input or unknown dispatched verification breaks the streak. Four consecutive rejected
  rounds use the existing model-protocol partial/blocked result with retained facts.
  This is not a page action/read budget or a new retry manager.
- Batch receipts preserve execution_stage and keyboard binding (explicit_target versus
  active_element); an available focus_before contains only structural attributes, not
  field values. These are diagnostics, not fresh identities or proof of business effects.
  An outer RPC timeout with no step receipts remains unknown. ACKed earlier steps in a
  returned partial batch remain ACKed; their diagnostics are retained in the journal.
- Dedicated browser logs append on reopen. Retargeting/disable closes the prior owned
  handler, so a new test path cannot continue writing into the prior run. Callers use
  OPENJIUWEN_BROWSER_AGENT_LOG_FILE for isolation; host rotation remains host-owned.

## 客户端执行的工具（client tools，当前契约）

- **声明**：`ToolCard(execution="client")`（`execution` 不进模型看到的 `ToolInfo`）。需要定制时继承
  `ClientTool`：`build_request(arguments, context) -> dict` 生成发给客户端的请求，
  `complete(arguments, result, context)` 把客户端结果变成工具输出，`context` 为
  `ClientToolContext(tool_call, session, agent, callback_context)`。`build_request` 抛
  `ClientToolUnavailable(message)` 时调用直接以工具错误结束，不联系客户端。参数必须是 JSON 对象。
- **执行**：所有 `before_tool_call` rail 放行后，`AbilityManager` 不调 `invoke`，而是抛
  `client_tool` 中断，请求为 `ClientToolRequest(tool_name, arguments, client_request)`，`arguments`
  是 rail 改写后的最终参数。权限 rail 把客户端工具当普通调用：放行 / 询问（批准后才发客户端请求）/
  拒绝（客户端收不到请求）。
- **恢复**：宿主用 `InteractiveInput.answer(interrupt_id, result)` 回答，结果经
  `ClientToolResult.coerce` 成为该调用的正常输出（键全属于 `status` / `content` / `is_error` /
  `data` 的 dict 是信封；其余 dict 整体作为结果，以 JSON 交给模型）。
  答复后的调用**不再经过 `before_tool_call`**：它在暂停时已经过了 rail，之后规则变化只影响后续
  调用，与已在执行的服务端工具一致。事件顺序：`before_tool_call` 一次、`after_tool_call`
  （`ctx.is_paused`）、带结果的 `after_tool_call`。
- **并行与部分回答**：一次恢复可只回答部分并行客户端调用；其余保持暂停、不重放（请求、
  `interrupt_id` 与载荷不变）。同一轮的图片消息等所有调用都有结果后才追加。
- **`parallel_safe=False`**：客户端暂停不阻塞同一批中排在后面的调用。
- **超时 / 断开 / 取消**：`timeout` / `client_gone` / `cancelled` 转成 `data["retryable"]=True` 的工具
  错误，提示模型调用可能已生效、先确认现状。客户端调用等待时用户发纯文本，该调用以 `cancelled`
  结束，文本附在结果里交给模型。
- 示例：`examples/client_tool/client_tool_demo.py`。

## 执行环境作用域（F_20261104_1720_tool-execution-environment）

1. 成员身份由所属 harness 的 BuildContext 解析，不从共享 session ID 或模型参数推断。
2. `AbilityManager.execution_environment_resolver` 在每次实际工具调用前获取不可变快照；
   `execution_environment_scope` 覆盖完整调用，取消和异常后恢复。无 resolver 时显式绑定空值。
3. `ExecutionEnvironment.values` 是默认增量，显式参数覆盖默认值，`overrides` 是最高优先级策略。
   null 表示从执行端基础环境删除变量。变量名采用可移植的 shell 标识符格式。
4. 本地执行复制基础环境；沙箱只接收增量。shell 的普通/流式/后台命令与 code 的普通/流式执行使用相同规则。
   传输保留变量名大小写及覆盖顺序；只有实际 Windows 执行端合并基础环境时按大小写不敏感处理。
5. 通用执行层不认识 Git 身份；平台通过 resolver 提供策略，不改共享工具实例和 os.environ。
6. 进程级环境、外部服务或不经过此调用链的独立 CLI 不会被自动配置。

## 内置英文工具说明的维护

内置说明和参数注释由各工具的 ToolMetadataProvider 直接提供。注册卡片、BM25 目录和模型声明使用同一来源，不在模型调用前按旧文本指纹替换。英文简写同步适用于各宿主；除下述 Todo 接口合并外，说明精简不改变工具名称、参数类型、必填项、枚举、执行校验或权限策略。外部 MCP 和注册的自定义 provider 仍拥有自己的说明。

动态 Agent 目录来自当前配置。内置类型向英文父 Agent 展示用途与浏览器能力约束，省略重复的子工具清单；显式配置的工具和自定义类型仍展示工具信息。

## Todo 整表写入

1. 注册 TodoWriteTool（todo_write），替代 todo_create/list/get/modify。旧工具类、TodoTool 和 create_todos_tool 导出不再提供，宿主需同步迁移。
2. 输入 todos 为完整有序列表，每项必填 id、content、status。沿用已有 ID；遗漏已有 ID 表示删除，[] 表示清空；同时最多一个 in_progress。已有条目的可选字段省略时保留原值。
3. 首次建表可省略 revision；更新必须匹配最新版本。冲突时返回 conflict=true 和最新快照，调用方合并后用返回版本重试，不覆盖并发更新。
4. TaskPlanningRail 通过运行时附件 todo_snapshot 提供当前列表和 revision，替代模型侧的独立读取工具。
   快照按会话缓存：无待办证据的新会话不探测存储；存在待办文件或已恢复会话时首次读取一次（读空也缓存），
   `todo_write` 结果、任务状态同步和持久化的会话状态更新缓存，避免每个 model call 都读取 `todo.json`；
   step 续跑滚回 `todo.json` 后使该会话快照缓存失效，下一次 model call 重新读取。
5. TaskPlanningRail 将运行时 SysOperation 传入 TodoWriteTool；全部持久化通过同一 FS 后端，沙箱路径不在宿主 resolve。直接构造时省略 operation 才采用本地默认。
6. 后端支持并声明 supports_conditional_write 时，首次写入使用 create_if_absent，更新使用 expected_content_sha256。对于没有该能力的沙箱，宿主可以显式提供按待办文件共享的异步互斥锁。同一把锁在读取、版本校验、写回、状态同步和断点恢复期间保护该文件，沙箱仍使用原有文件系统。宿主需确保所有写入进程共用此锁。缺少后端能力及宿主锁时拒绝注册。宿主锁的普通写入路径不保证沙箱进程在写入中断时保留上一版本。
7. 本地条件写在既有写锁内暂存完整内容后原子发布，失败保留原版本。状态同步和取消按最新列表合并并有限重试，保留并发新增条目；超过重试限额明确报错。

## read_file 分页与图片边界

1. 文本 offset 表示跳过的行数，从 0 开始；limit 为正整数，默认和最大 2000。运行时兼容整数字符串，归一化后按相同范围检查；布尔值、浮点数、小数字符串及其他无效类型返回工具错误，不截断小数。显示行号属于原文件，空行保持。结构化结果的 next_offset 等于实际 end_line，只有下一次读取才能确认是否到达 EOF。
2. 选中正文同时受 256 KiB 与既有 token 上限约束，显式 limit 不豁免字节检查。失败不附加全文；继续提示仅由 render_for_llm 加入模型文本，不写入结构化 data.content，不计入 line_count 或读覆盖区间。依赖正文的 RSI 等消费者继续取得带原始行号的正文。
3. 图片输入上限 50 MiB、6400 万像素、单边 65535；必须成功解码。按 EXIF 修正方向、等比规范化到长边 1536，仍超过输出预算才使用既有 800/400 档。原始编码更小不能绕过几何限制。
4. 透明图片压缩保留透明度；重编码前将目标格式不支持的图像模式转换为 RGB/RGBA，兼容 CMYK、浮点等 TIFF。缺少 Pillow、损坏或超限输入返回工具失败，不发送未经检查的原始图；解码失败与编码失败分别报告。数据通过现有 ToolOutput 多模态通道交给支持图片的宿主。

## 工具撤销对工具的要求（S_20）

开启工具撤销（`RevertManager.attach` 或注册 `rails()`）后，撤销会在运行时改动以下工具卡片，卸载时还原：

- `bash`、`powershell`、`code` 的 `input_params` 加 `side_effect`（必填）、`reverse_command`、`external_paths` 三个参数，模型按调用声明效果（S_20 不变量 28）。
- 可能有改动的工具卡片设为 `parallel_safe=False`，同一步的这些调用逐个执行；只读工具和服务器标了 `readOnlyHint` 的 MCP 工具照常并行。

以下行为不受撤销开关影响，宿主读工具结果时适用：

- bash、PowerShell 的后台启动返回 `BackgroundShellOutput`（`ToolOutput` 子类）。模型看到的仍只有 `{"pid", "status": "started"}`；
  `ownership_receipt` 不序列化，只在进程内交给撤销，用于之后停止这个进程。
- 前台命令启动后超时：`ExecuteCmdData.timed_out=True`，bash 结果的 `data` 带 `timed_out: true`。命令可能已经生效。
- `cron_delete_job` 返回 `{"job_id", "status", "deleted", "message"}`，`status` 为 `deleted`（确认已删）、`pending`（已提交未确认）或
  `not_deleted`；后端 `delete_job` 可以返回 `bool` 或这样的回执。
