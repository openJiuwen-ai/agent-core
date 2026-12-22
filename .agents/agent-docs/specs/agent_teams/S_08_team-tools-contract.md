---
title: Team Tools Contract
author: alan_cheng
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: S_08_team-tools-contract
type: S
modules:
- openjiuwen/agent_teams
files: []
author_email: chengshuo5@huawei.com
---

# Team Tools Contract

## Organization 工具

Organization 工具复用 TeamTool、现有工厂和 Leader 权限装配，使用独立的组织工具命名空间。
普通成员不能通过创建组织获得 Leader 管理权限；完整组织约定见 [S_29](S_29_team-organization.md)，
工具用途、角色限制及使用顺序见中英文 Team Organization 指南，不另生成 API 文档。

## `TeamBackend` lifecycle callbacks

`TeamBackend.__init__` accepts `on_team_built` and `on_team_cleaned`
callbacks for checkpoint DB lifecycle state. `on_team_built` fires after
`build_team()` creates the team DB row and initial members; `TeamAgent`
persists `db_state=created` and flushes the checkpoint. `on_team_cleaned`
fires immediately after `clean_team()` deletes the team DB row, before
best-effort filesystem cleanup and event publishing; `TeamAgent` persists
`db_state=cleaned`, flushes the checkpoint, and latches
`TeamAgentState.team_cleaned`. Tool `invoke(**kwargs)` must not receive or
mutate the session directly; checkpoint lifecycle writes stay behind the
`TeamBackend -> TeamAgent` callback boundary.

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/agent_teams/tools/` |
| 最近一次修订日期 | 2026-12-22 |
| 关联 feature | F_10_temporary-leader-clean-team-stream-end.md、F_13_human-agent-send-message.md、F_24_agent-time-awareness.md、F_38_team-teammate-worktree-isolation-agenttool.md、F_55_create-task-atomic-graph-and-depended-by-contract.md、F_57_tool-variants-and-templated-descriptions.md、F_59_condition-named-task-state-machine-with-verify-gate.md、F_62_scheduled-dispatch-runtime-and-review-voting.md、F_64_message-channel-policy-and-content-size-guard.md、F_75_fork-context-inheritance.md、F_76_leader-progressive-policy-disclosure.md、F_82_reassign-before-a-task-starts.md、F_109_send-message-recipient-parameter-split.md、F_113_external-harness-builtin-model-selection.md、F_118_task-scoped-member-lifetime.md、F_119_scheduled-completion-handoff-via-note.md、F_120_autonomous-completion-summary-and-note.md、F_123_team-tools-direct-under-progressive-exposure.md、F_125_team-expert-catalog-and-spawn.md、F_20261022_2319_inline-member-worktree-isolation.md、F_128_scheduled-member-subtasks.md、F_129_task-revision-and-staleness.md |

## 范围 / 边界

本规约只管 **`agent_teams/tools/` 这一层暴露给 LLM 的"团队工具集合"**：
工厂入口、`ToolCard` 命名、描述文本如何分发到磁盘、按角色筛选的逻辑、
`teammate_mode` / `exclude_tools` / `lang` 这几个工厂参数的语义。

**不管**的事情：

- `TeamBackend` / `TeamTaskManager` / `TeamMessageManager` 的内部实现——
  那是后端层，工具只是它们的 LLM 适配器。工具不直接读写 `TeamDatabase`。
- `TeamToolRail` 怎么把工具挂到 DeepAgent——那是 `rails/team_tool_rail.py`
  的事，本规约只规定它必须经过 `create_team_tools` 这一道门。
- `WorkspaceMetaTool` / `EnterWorktreeTool` / `ExitWorktreeTool`——
  workspace 工具属于 `team_workspace/` 子系统，worktree 工具属于
  `harness/tools/worktree`。只有 `WorkspaceMetaTool` 会由 `TeamToolRail`
  在工厂返回值之上 **追加**挂载；team 场景不再把
  `EnterWorktreeTool` / `ExitWorktreeTool` 作为成员工具暴露，也不能通过
  `exclude_tools` 改写这条边界。
- 系统提示词（`prompts/`）。提示词写"角色身份与决策原则"，工具描述写
  "操作过程"，两边内容禁止重复——这是分层契约。
- 运行时硬编码字符串（dispatcher 通知 / 默认 desc）走 `agent_teams/i18n.py`，
  本规约只管工具描述文本。

## 不变量

下列断言在任意时刻必须为真。违反任何一条都属于设计退化，不是"暂时绕一下"。

1. **唯一工厂**：从 `agent_teams.tools` 拿团队工具的合法路径只有
   `create_team_tools(...)`。其他模块不得直接 `import` 具体工具类
   （`BuildTeamTool` 等）来自行装配——绕开工厂就绕开了角色筛选、`teammate_mode`
   门禁、`exclude_tools` 屏蔽和 `_wrap_invoke_with_logging` 包装。
2. **ToolCard ID 全局前缀**：每个团队工具的 `ToolCard.id` 形如
   `team.{name}`。`name` 在团队工具集合内全局唯一，不允许跨角色重名。
   下游（rails、日志、UI 标签、Runner.resource_mgr）按 `team.` 前缀解析。
3. **ID 在 inprocess spawn 模式下需要再追加 team/member 后缀**：
   `Runner.resource_mgr` 是进程全局的；多成员共进程时 `TeamToolRail.init`
   的 `qualify_ids=True` 分支会把每个 ID 改写成
   `team.{name}.{team_name}.{member_name}`。这是 ID 命名约定的合法**扩展**
   而不是**例外**——在 ResourceManager 层看到的 ID 仍然以 `team.` 开头。
4. **描述文本是行为契约，不是 feature 摘要**。每条工具描述必须显式覆盖
   "什么时候调"、"什么时候不要调"、"昂贵操作的代价信号"。把工具说成
   "send a message" 是简介；说成"广播是 team-size 线性的，少用"才是契约。
5. **长描述住 Markdown，参数串住 dict**：超过几行的 `_desc` 一律落到
   `tools/locales/descs/<lang>/<domain>/<desc_key>.md`；参数描述 / 短串留在
   `locales/<lang>.py` 的 `STRINGS`。Markdown 优先级高于 dict——同一
   `_desc` 同时存在两处时 Markdown 覆盖 dict（迁移完成后必须删 dict 项）。
   `desc_key` 通常等于工具 `name`，但**同一工具的不同形态各有自己的 key**
   （`send_message` / `send_message_scheduled`）——形态类自己选 key，见不变量 18。
6. **缺失即报错，不静默回退**：`Translator` 找不到 `_desc` 抛
   `FileNotFoundError`，找不到普通键抛 `KeyError`，找不到 `{{slot}}` 对应的
   片段文件抛 `FileNotFoundError`（消息带期望路径），渲染后仍残留 `{{` 抛
   `ValueError`——全部在构造期就炸；不允许返回空串、占位符、英文兜底等
   "善意"行为。特别地：**禁止把不完整的 kwargs 交给 `PromptTemplate.format`**，
   因为 `PromptAssembler.prompt_assemble` 会把缺失的 key 原样回填成 `{{key}}`
   字面量，静默泄漏给 LLM。槽由 loader 从模板自身枚举并强制填满。
   **唯一的例外是 capability 槽**：调用方用 `t(desc_key, omit={"<slot>"})`
   点名哪些槽因能力关闭而收敛为空串（`fork_usage` 是范本）。这不是"缺失回退"
   ——省略的槽由调用方显式列出，没被点名的槽照旧必须有片段文件，缺了照旧炸。
   omit 用的信号必须与塑造 schema 的信号同源，见不变量 12。
7. **每条 ToolCard 描述都过 Translator**。工具构造器拿到的是同一个
   `t: Translator` 闭包，`ToolCard.description` 必须由 `t(name)` 提供，
   不许在构造器里写硬编码字面量。
8. **计划与审批工具的模式门控**：`approve_plan` 只在
   `teammate_mode == "plan_mode"` 才进入 leader 工具集；`submit_plan` 只在
   `teammate_mode == "plan_mode"` 才进入 teammate 工具集；`build_mode` 下默认不包含。
   但当 `team_permissions_enabled=True` 时，`approve_tool` 在 `build_mode` 下也保留——
   leader 需用它解决 teammate ASK interrupt。human_agent 工具集不受实际影响。
9. **`exclude_tools` 是减法，不是注册口**。它从角色集合里**移除**给定名字，
   不能通过它注册新工具。新工具靠的是工厂里的静态 `all_tools` 字典。
10. **角色集合互相对称**：
    - leader = `LEADER_ONLY_TOOLS ∪ SHARED_TOOLS`（**dispatch-invariant**：leader 的
      工具*名字*不随 dispatch mode 变，`create_task` 只是换了形态）
    - teammate = `MEMBER_TOOLS_BY_DISPATCH[dispatch_mode]`，即
      `autonomous → MEMBER_ONLY_TOOLS ∪ SHARED_TOOLS`、
      `scheduled → MEMBER_ONLY_TOOLS_SCHEDULED ∪ SHARED_TOOLS`（其中 `create_task` / `update_task` 只在
      `member_subtasks_enabled()` 时保留，见不变量 30 / 31）。未知 dispatch
      值直接 `KeyError`（下标而非 `.get`）——静默回退会把自主认领路径交给一个
      调度模式的成员。
    - human_agent = 显式枚举的 `HUMAN_AGENT_TOOLS`，**不沿用** `SHARED_TOOLS`。
    Human agent 不得拿到 `claim_task`——它属于**自主认领模式**的 teammate 路径，
    人类化身只能等 leader 通过 `create_task(..., assignee=...)` / `update_task(assignee=...)`
    显式指派；可运行的人类预指派任务由后端进入执行态，不要求人类自行认领。同理
    `scheduled` 的 teammate 也拿不到 `claim_task`：那里根本没有认领这回事。
    Human agent **可以**拿到 `send_message`，但其使用规则由 `team_hitt`
    prompt section 强约束：仅在用户当轮 Inbox 输入里明确下达「转告 /
    通知 / 回复 `<member>`」时调用，禁止自主发声。选择 prompt 而非
    `invoke()` 内的 caller-role 分支，是因为「该不该转发」属语义判断，
    适合 LLM 在 prompt 引导下处理；工具实现保持单一职责。
11. **`view_task` 是唯一对 leader / teammate / human_agent 三方都开放的
    任务读取工具**。autonomous 的 teammate 用 `claim_task`，human_agent 与
    scheduled 的 teammate 用 `member_complete_task`，leader 用 `update_task`
    ——三个写入路径不互相替代，**禁止用同一个工具按调用方角色分支**。哪个
    写入路径被注册是**装配期**的集合选择（不变量 10），不是 `invoke()` 里的
    `if`。`send_message` 是另一个三方共享的名字，但它有两个形态（不变量 18）；
    human_agent 视角下的语义约束在 prompt 层（见上一条），不在 `invoke()` 内。
12. **每种成员一个独立 spawn 工具**——按"成员是什么"拆，不按"怎么运行"拆：
    AI 队友（`spawn_teammate`，本地 LLM 或第三方 CLI）/ 人类（`spawn_human_agent` /
    `spawn_passive_human`）/ bridge（`spawn_bridge_agent`），schema 扁平、无 role 分支。
    外部 CLI 成员对 leader 而言就是 AI 队友，区别只在运行时，所以没有单独的 spawn 工具
    （`spawn_external_cli` 已并入 `spawn_teammate`，F_127）。能力关闭时对应工具**根本不
    注册**到 leader 工具集——`create_team_tools` 按 `hitt_enabled()` /
    `bridge_enabled()` 门控；`invoke` 内保留同名
    防御性检查作为运行时降级兜底并给出明确指引（如 `enable_hitt=False`）。
    human 成员的 `model_name` / `prompt` 直接不在 `spawn_human_agent`
    的 schema 中暴露（schema 即契约），无需运行时拒绝。`spawn_teammate`
    始终注册。
    后端的能力门是工具显式校验，不是隐藏断言。
    **门控的粒度可以细到属性**：`spawn_teammate` 永远注册，但上下文继承
    （F_75）是可选能力——`fork_enabled()`（即 `TeamAgentSpec.enable_fork`）
    为 False 时它的 `fork` / `fork_source` / `fork_mode` 三个属性不进 schema，
    `checkpoint` 工具整个不注册。**schema、描述、工具注册三者必须由同一个
    信号门控**：描述里的 `{{fork_usage}}` 槽与这些属性同生同灭（不变量 6），
    否则 leader 会围绕一个它填不了的参数反复权衡——读得到、用不了的提示词
    比缺失的提示词更糟。属性级门控同样保留 `invoke` 内的防御性检查：MCP
    客户端直接调 `invoke`、不校验 schema，被省略的属性必须在那里被拒，且
    要拒在写成员行之前。
    在第三方 CLI 上运行也是同一模式（F_127）：信号是 `external_cli_kinds()` 非空，同时门控
    `spawn_teammate` 的 `cli_agent` / `external_cli` 两个属性、`model_name` 描述追加的外部 CLI 规则与
    描述槽 `{{external_cli_usage}}`；字段结构与调度模式 `create_task` 内联 `member` 一致。写库前
    依次拒掉：门关时偷传的 `cli_agent` / `external_cli`、非对象或缺 `cli_agent` 的 `external_cli`、
    与 `cli_agent` 同时出现的本地专属字段（`isolation` / `permissions` / `fork` / `fork_source` /
    `fork_mode`）。外部 CLI 分支一律经 `tool_member.register_external_cli_member` 登记
    （`role_type='external_cli'`），本地分支经 `register_teammate`；`desc` 两种成员都必填，`prompt`
    都可选。
    `external_cli.builtin_model` / `effort` 嵌套在其中（F_113）：
    信号是 `builtin_models_enabled()`（某个声明的 CLI kind 带
    `builtin_models` 目录），同时门控这两个属性、描述槽
    `{{builtin_model_param_rows}}` / `{{builtin_model_usage}}` 与 leader 工具
    `set_member_model` 的注册。`builtin_model` 与 `model_name` 互斥（前者跑
    CLI 自身登录，后者跑 pool 端点），`effort` 必须伴随 `builtin_model`，名字与
    强度只接受目录中声明的值。`set_member_model` 先落库再推活成员，返回的
    `applied_live` 告诉 leader 是下一 turn 生效还是下次启动生效；`model_ref`
    非空的成员（pool 端点或已持久化的认证 fallback）一律拒绝。
12a. **专家工具（`EXPERT_TOOLS` = `view_experts` / `view_expert_groups` / `spawn_expert`）只按一个
    信号门控：宿主是否注入了 `ExpertCatalog`**（`create_team_tools(expert_catalog=...)`，由
    `TeamRuntimeManager.set_expert_catalog` 经 leader 装配注入，F_125）。没注入时三者都不构造、都被
    减掉，`create_team_tools` 的输出与没有本特性时逐字节相同；注入后只进 leader 工具集。三者同生同灭，
    绑定专家团的 Team 不会单独多出 `spawn_expert`。同一信号还门控调度模式 `create_task` 内联 `member` 的
    `expert` / `group` 属性：内联成员按专家模板创建时与 `spawn_expert` 共用 `ExpertTemplateResolver`
    （模板来源、人设、显示名去重、`options.agent_template`），外部运行时专家同样可以内联。查看工具只读 core 卡片（`read_agent_template_card` /
    `read_agent_group_card`），读不出的包跳过并记 warning；只有 `spawn_expert` 调用完整加载器。两个查看工具
    `list` 的 `query` 是相关度检索而不是过滤：按 BM25（core `BM25Index`）对加权字段打分，名字与 `query`
    完全一致（不区分大小写）的排第一，其后按分数降序，只以子串命中的排在最后，同分保持目录顺序；
    `view_expert_groups` 先按 `capabilities` 过滤再排序。`view_experts` 有可选 `group`：给了团名就在该专家团内
    检索 / 查看（`list` 列出 `leader` 以外的成员并带 `spawnable` / `predefined`，`get` 的 `name` 是成员名），
    `"*"` 表示只看单个专家；**不传 `group` 时的默认范围在 `dispatch_mode == "scheduled"` 且团队绑定了专家团时是
    绑定团**，其余情况是单个专家。描述里讲默认范围的 capability 槽 `view_experts_bound_scope` 与之同一门控，
    leader 系统提示词的 `team_bound_group` section 也是（见 S_09 1b）。三个
    工具不在事件循环线程上做文件 IO：包读取经 `asyncio.to_thread` 在工作线程里执行。
    `spawn_expert` 是又一个 `_SpawnToolBase` 子类：模板来源由 `group` 决定（等于
    `TeamAgentSpec.agent_group_name` 且宿主把该成员组装进了本 Team spec（预定义成员）时取 spec，不调目录、不读磁盘；
    spec 里没有的绑定团成员（调度模式团队从空名册起步）与其它来源一样经目录
    定位 + core 加载器），`desc` / `prompt` **只追加不覆盖**模板描述与人设，成员行写
    `options.agent_template`。外部运行时模板与 `spawn_teammate` 的外部 CLI 分支**共用**声明检查
    （`check_external_cli_declared`）与模型 / 认证回退 / 内置模型规则（`ExternalCliModelRules`），只对
    外部 CLI 有意义的参数收在可选对象 `external_cli` 中，其 `builtin_model` / `effort` 属性与
    `spawn_teammate.external_cli` 同一门控（`builtin_models_enabled()`）；本地专家传入 `external_cli` 在写行前报错。
13. **每个 `TeamTool.invoke` 必须返回 `ToolOutput`，永不抛**。工具内部
    `try / except` 捕获后端异常，落 `team_logger.error`，转成
    `ToolOutput(success=False, error=...)` 返回；不允许把 `Exception`
    透出到 ability 层。
14. **`render_for_llm` 是 LLM 看到的唯一文本**：它是 core `Tool` 上的渲染方法
    （harness `S_05` 不变量 11），ability 层构造工具结果 `ToolMessage` 时直接调用
    `tool.render_for_llm(output)`；外部出口（team MCP server、Claude SDK MCP、skill
    CLI、被动成员执行器）也调用它，文本与进程内一致。`invoke` 返回的 `ToolOutput`
    原样保留给事件 / 日志等程序消费者用。新工具如果不显式覆盖 `render_for_llm`，
    就只会得到 core 默认渲染（有 `data["content"]` 取它，否则 JSON 兜底）——意味着
    token 浪费，应当显式覆盖。
    `view_task` 的 list / detail 两级输出都把 `updated_at` 经
    `timefmt.format_time_context` 渲染为「绝对本地时间 + 相对差」，给 LLM
    任务停留时长的时间感（`render_for_llm` 签名不可加参，内部取 `get_current_time()`，
    用 `updated_at is not None` 守卫 `exclude_none` 剔除的情况）。
    两级输出也都点名任务的负责人：list 档写 `assignee=<成员名>`，get 档写 `Assignee: <成员名>`，
    任务**未结束**（状态不在 `TASK_TERMINAL_STATUSES`）且负责人仍在名册时再跟上
    `[<MemberStatus 值>]`（`assignee=dev-1[busy]`）。成员名即 `send_message` 的收件人；成员状态
    让读者分清"有人在做"与"负责人已停 / 已出错"，后者才需要介入。状态在读取时由一次名册投影
    （`member.get_member_roster`）取得，不随任务行持久化；已结束的任务只留成员名——那时的
    负责人是历史，挂上他此刻的状态会被读成一个不存在的问题。`action=in_review` 不带成员状态
    （验证者要看的是交付物，不是作者的运行状态）。见 `F_20261110_1912_view-task-names-the-assignee-and-its-status`。
15. **Card / Config 分层**：`ToolCard` 只承载可序列化的 `id` / `name` /
    `description` / `input_params`；`teammate_mode` / `model_config_allocator` /
    `agent_team` 这类运行时句柄属于工具实例的私有字段，禁止下沉
    到 `ToolCard`。
16. **一成员一活跃任务，改派不取消成员**：一个成员同一时刻至多持有一个**活跃**任务。
    "活跃" = `{PLANNING, IN_PROGRESS, IN_REVIEW}`——三个 owned 非终态处境（plan 闸 / 执行 /
    verify 闸），两模式统一（见 F_59）。
    `ClaimTaskTool`（teammate 自认领）、`UpdateTaskTool`（leader 指派）、
    `TeamTaskManager.start_task`（调度器开工）在写状态前经
    `TeamTaskManager.get_other_active_task_id(member, exclude_task_id)`（DB 层单列 `task_id`
    投影 + `LIMIT 1` 的存在性探测，`status IN (PLANNING, IN_PROGRESS, IN_REVIEW)`，不物化该成员
    的全部活跃行）校验，命中即拒绝（`exclude_task_id` 放行幂等 re-claim / re-assign / re-start
    同一任务）；`UpdateTaskTool` 的校验落在改派**之前**，
    拒绝时原任务与当前 owner 均不受扰动。改派已有 owner 的任务走
    `TeamTaskManager.reassign`——DAO 层**原子 CAS 交换 assignee**。执行中的任务转为归新负责人所有的 `PENDING`，
    由新负责人领取或由调度器开工。其他可改派任务维持原状态。可改派状态集是 `TASK_REASSIGNABLE_STATUSES`
    = {`PENDING`, `BLOCKED`, `IN_PROGRESS`}（`schema/status.py`）：前两个是"有主但没开工"
    （调度模式的常驻态、以及创建时预指派的自主任务），交接不丢任何在途工作，是**最安全**
    的改派时机（例外：有未终态子任务的 `BLOCKED` 父任务已做了一半，`reassign` 拒绝，见不变量 30）；`IN_PROGRESS` 代价是原 owner 的在途推理，由 `TASK_REVOKED` 让它停手。
    两个 gate（`PLANNING` / `IN_REVIEW`）被排除——各自有一份绑在**当前** owner 身上的产物
    （已提交的计划 / 正在被评判的成果），换人会让产物归属到没做过它的人头上。
    改派发 `TASK_REVOKED` 通知原 owner、`TASK_CLAIMED` 通知新 owner，
    **不发 `TASK_RELEASED`**（不会 spurious 唤醒空闲 teammate）、**不再** `cancel_member`
    （那会连带取消原 owner 的其它 claim 与 in-flight round）。见 F_54 / F_56。
17. **取消 / 编辑执行中任务用任务级信号，不取消成员**：cancel 一个执行中任务、或改其
    标题 / 内容，都**不再** `cancel_member`。cancel 发 `TASK_CANCELLED`（带 `member_name`）
    让该成员经 `on_task_cancelled` 停手；编辑**保持任务 IN_PROGRESS**（DAO 放开 PLANNING /
    IN_PROGRESS 可编辑，仅 IN_REVIEW 锁——验证期内容冻结），发 `TASK_UPDATED`（带 `member_name`
    与写事务内读回的 `status`，见 B_03）。自主模式下该成员经 `on_task_updated` 收到任务修改告知（由其 `TaskRevisionTracker`
    产出、带修改说明，提示重看后继续，任务仍归它，F_129）；调度模式由调度器推送最新内容（`S_22` 不变量 19）。**仍在团队中的**人类成员持有的任务对 cancel /
    reassign / **改标题·内容**三者都 leader-immutable（HITT 锁，key 在
    `TeamBackend.is_live_human_agent` / `live_human_agent_names`，**不是**裸 role——见
    `S_07` 运行约束 3），故这些信号的 `member_name` 永不指向一个**在队**的 human avatar。
    leader `shutdown_member` 让人类退队后锁即解除，其遗留任务按普通遗留任务 cancel /
    reassign，此时信号可以携带那个已退队人类的 `member_name`——它的 avatar 已无 runtime，
    没有 handler 消费，不产生行为。见 F_56。
18. **工具形态在装配期选择，不在 `invoke` 里分支**（F_57）。一个*形态*保持
    `ToolCard.id` / `name` 不变，替换 schema、描述与行为。形态选择发生在
    `create_team_tools` 构造 `all_tools` 的那一刻，用**模块级字面量表**
    （`_CREATE_TASK_CLASS` / `_SEND_MESSAGE_CLASS` / `_MEMBER_COMPLETE_DESC_KEY`）
    查表——形态是闭集，缺失组合抛 `KeyError`，不做注册表、不静默回退。
    形态间怎么共享代码**取决于共享的是数据还是行为**，用最轻的手段：`create_task`
    的三个形态（autonomous / scheduled leader / scheduled 成员子任务，F_128）各自独立，只共享模块级纯函数（`_task_node_schema` / `_validate_task_batch`），
    `invoke` / `render_for_llm` 各写一遍；`send_message` 的两个形态共享 `_SendMessageBase`，
    因为共享的是真实投递行为（`_send` / `_multicast` / `_broadcast`），子类只有自己的
    收件参数 schema 与一条直线 `_dispatch`。**不为「形态就该有基类」的对称感去造 `_XxxBase`**。
    无论哪种，形态子类里都**零形态分支**，因此不变量 12（schema 扁平、invoke 直线、
    无 role 分支）对每个形态仍成立。
    `send_message` 的形态是 `(dispatch_mode, leader|member|member_peers)` 二维：scheduled 下
    leader 仍要广播 / 多播 / `_auto_start_members`，只有成员侧收敛成
    `ReportToLeaderTool`（`to` 收成 `enum ["leader", "user"]`——`"leader"` 是
    **角色占位符**，工具在投递时经 `TeamBackend.resolve_leader_member_name()`
    翻译成真实 leader member_name。schema 不泄漏具体身份、构造期也不需要知道
    leader 是谁；leader 名不从装配链传，而是从 `team_info` DB 行（build_team
    写的 source of truth）查一次并缓存——leader 一个 team 内不变）。
    **这个 role 维度必须由类的选择吸收，不能塞进描述模板**——leader 与成员共享
    `ToolCard.name`，若按 dispatch 挑描述片段，scheduled 的 leader 会拿到与其
    行为相反的描述。`ReportToLeaderTool` 的 enum 是给宿主 LLM 的契约，
    `_dispatch` 里的白名单是给 MCP 客户端的执法（`mcp/server.py` 直接
    `invoke`，不校验 schema）——两层都必须有，不是重复。
    **例外：团队开启成员间通信（`TeamAgentSpec.enable_member_messaging`，F_126）**时，
    scheduled 成员落到 `member_peers` 列，形态是 `ScheduledPeerMessageTool(SendMessageTool)`：
    完整 reach（单播 / 多播 / 广播），同时保留 `"leader"` 角色词（`to` 与 `targets` 中都在投递
    时解析成真实 leader，解析不到软失败）。列由工厂的 `_send_message_reach` 按
    `TeamBackend.member_messaging_enabled()` 选，leader 与 autonomous 成员的格子不受开关影响；
    描述 / 参数用独立 desc_key `send_message_scheduled_peers`。同一门控信号也决定 dispatch
    提示词的 `{{member_messaging}}` 槽（见 S_09），工具与提示词同源。
    `SendMessageTool` 还在工具边界拒绝 leader `to = "user"`：leader 的普通文本输出
    已直接展示给用户，写入 user pseudo-recipient mailbox 会产生无人标记已读的消息。
    teammate / human_agent 发给 `user` 的既有语义保持不变。
    参数描述的**复用是免费的**（形态同 `name` → `t(tool, "param")` 同 key），
    **扩展就是加 key**；语义变了的同名参数用新的 desc_key 命名空间
    （`send_message_scheduled.to`）。**绝不让 resolver 学会 variant**。
19. **`create_task` 的 `assignee` 与任务图同一事务落库**（F_57 / F_59 / F_62）。scheduled
    形态**每个任务必须有承担者**（scheduled 成员不自主认领，无主任务不会被调度）：`assignee`
    指向已存在成员，或 `member` 对象随任务**内联创建**一个（F_118，见不变量 25），二者在
    `invoke` 里二选一校验（schema 无 `anyOf`，故 `required` 不再列 `assignee`；唯一宽容：
    `assignee` 恰等于同节点 `member.member_name` 时视为冗余而非冲突，照常创建并在结果里附提醒，
    指向他人才报冲突）；随 `TaskGraphSpec` →
    `NewTaskSpec` 进同一次 `mutate_dependency_graph`。**每个任务一律 seed `PENDING`**
    （携带 assignee）：无依赖 → 停在 `PENDING(assignee)`（"已指派未开始"），带依赖 →
    refresh pass 翻成 `BLOCKED(assignee)`。指派与开工是两个事件，故创建期**不再** seed
    执行态。**例外**：`assignee` 是仍在队的人类成员且任务经 refresh 后可运行时，
    `TeamTaskManager` 在图事务提交后立即调用 `start_task()`，让任务进入 `IN_PROGRESS`
    （或 plan-mode 的 `PLANNING`）；依赖解除时同样由 `TeamTaskManager._handle_unblocked_tasks`
    对刚解锁的人类预指派任务执行这一步，且保留 `TASK_UNBLOCKED` 作为依赖解除事实。
    DAO 仍只负责 `BLOCKED <-> PENDING` 的依赖图刷新。
    禁止「建图后逐个 `assign()`、失败的记为 deferred」——那会给原子的
    `create_task` 引入不可回滚的部分成功态。`PENDING(assignee)` 的开工（build 成员 →
    `IN_PROGRESS`、plan 成员 → `PLANNING`，DAO `start_task(to_status=...)` 参数化）由
    `TeamTaskManager.start_task` 完成，调用方是 `agent/scheduling/` 的 `TeamScheduler`
    （见 `S_22`），或上述 human-agent 后端编排路径。scheduled 形态额外带可选 `max_review_rounds`（整数 ≥1，验证返工轮数
    上限，须伴随 `reviewer`，亦可经 `update_task` 事后设置）。
20. **verify 闸：reviewer 由 leader 指派，裁决策略按生效分发模式二分**（F_59 / F_62）。任务的
    `reviewer` 列（JSON 结构化对象列表 `[{type, reviewer_id, instruction}]`，F_73）经 `create_task` /
    `update_task` 由 leader 指派，可多个；reviewer **不是名册成员**——调度器按 `type` 为每个
    reviewer 拉一次性 harness 投票（`S_22`），工具边界只守 `reviewer_id ≠ assignee`（不可自审）。author 经 `member_complete_task` /
    `claim_task(completed)` 完成时，`complete()` 按有无 reviewer 分流：有 → `IN_PROGRESS →
    IN_REVIEW`（发 `TASK_SUBMITTED_FOR_REVIEW`，不解依赖、author 不释放，同一 UPDATE 里
    `review_round += 1` 开新轮）；无 → 直接 `COMPLETED`。`verify_task` 守卫两种模式相同：任务须
    `IN_REVIEW`、caller ∈ `reviewer` 列且 ≠ author；进 autonomous / scheduled / human_agent
    成员集，不进 leader 集。裁决语义按 dispatch_mode（静态 spec 配置）二分，**描述随语义
    分离**（desc_key 形态 `_VERIFY_TASK_DESC_KEY`：`verify_task` / `verify_task_scheduled`）：
    - **autonomous** — 首裁即决：`pass` → `IN_REVIEW → COMPLETED`（解依赖，发 `TASK_VERIFIED`）
      / `fail` → `IN_REVIEW → IN_PROGRESS`（返工，`feedback` 定向 author，发
      `TASK_REVISION_REQUESTED`）。
    - **scheduled**（F_62）— 只记一票：追加票行（`team_review_vote_*`，重复调用 = 改票取最新）
      + 发 `TASK_REVIEW_VOTE`（带票数快照），**不翻转状态**；判定与翻转由 leader 调度器经
      `TeamTaskManager.settle_review(decision, feedback)`（无 reviewer 资格守卫、`IN_REVIEW`
      源态 CAS）完成，阈值/轮数/停摆语义见 `S_22`。
    `view_task(action=in_review)` 是 reviewer 拉取待验证任务的入口。
21. **dispatch_mode 是静态 spec 配置，`build_team` 不选择协调模式**（F_62）。系统提示词与
    工具描述按模式在构建期装配、每套一份、互不混写；`build_team` 的运行时开关只有
    `enable_hitt` 与 `enable_task_verification`（后者是提示词驱动的"验证预期"开关，
    **且本身受 dispatch 门控**，见不变量 21b；覆盖值随 spec 记录的 `dispatch_mode`
    一起写进 `team_info` 行——行是记录，spec 是运行时真相）。

21a. **`build_team` 的返回值承载 leader 的全部协同准则**（[[F_76]]）。leader 的系统提示词只留
    一段 bootstrap（身份 + build_team/swarmflow 分流 + "先建队"），role / workflow / dispatch /
    lifecycle / HITT / inbound-tags 全部由 `render_for_llm` 附在建队结果之后下发，内容经
    `prompts.build_leader_policy_disclosure(...)` 按本次调用选定的模式裁剪。三条约束：
    **只在成功路径附加**；**HITT 段按 `output.data["enable_hitt"]` 即实际生效值 gate，不是 spec
    天花板**；`BuildTeamTool` 因此需要构造期拿到 `language` / `lifecycle` / `teammate_mode` /
    `team_mode` / `dispatch_mode`（`create_team_tools` 的 `team_mode` 参数即为此新增，它不改变
    任何工具的 schema）。这不违反不变量 21——模式仍由 spec 静态决定，`build_team` 只是**读**它
    来决定披露哪一套。

    - **`build_team` 因此必须对已存在的团队幂等**：它是准则的唯一交付点，所以"团队已经在了"不能
      是失败。`TeamBackend.build_team` 开头查团队行，命中则走 `_reattach_team` 接管——**写零行、
      注册零人**（名册与成员配置是既成事实，teammate 由 `recover_team` 从那份名册拉起），生效的
      verification flag **从行里读回而非重算**（团队既有配置优先于本次调用的能力参数），
      `on_team_built` 照常触发（本 session 的 checkpoint 必须记下团队行存在），
      **不发 `TeamCreated`**（什么都没被创建）。返回值首行区分 `Team created:` /
      `Existing team taken over:`，准则正文两条路径逐字相同。
      **要覆盖的场景是 `NEW_TEAM_IN_SESSION`**（新 session 接手已有团队）：child agent session 共享
      team session id，所以换 session 等于换掉 leader 的整段对话历史，那条带准则的 tool result
      不在了，而团队、名册、任务都还在。
    - **`COLD_RECOVER` 则相反：必须拒绝，不是幂等服务**。它是同一个 session 继续跑，历史恢复，
      准则还在其中，且那条 tool result 由 `team_policy` 重注入保证**不会被压缩掉**——再调一次
      永远拿不到新信息，只白烧一轮。`BuildTeamTool.invoke` 在 `backend.rejects_rebuild()` 为真时
      直接返回失败。判据是 `_history_restored`（由 `TeamAgent.recover_from_session` 置位，该方法
      即冷恢复入口）**与**团队行仍在，**两个条件缺一不可**：恢复出来的 leader 若接的是一个已被
      解散的团队（自己的 `clean_team`，或 operator 的 `delete_agent_team`），团队行已消失，
      那时它确实需要重新建队。

21a-1. **`bootstrap_mode="framework"` 的 leader 工具集不含 `build_team`**（[[F_122]]）。框架在
    `kernel.start()` 里建队（`TeamBackend.build_team` 程序化调用，`overrides=None`，生效能力 = spec
    天花板），准则改由 `TeamContextTracker` 以 `<team-policy>` 块随首条输入投递，于是 `build_team`
    没有任何剩余职责——工具在、描述在，模型就会去调，所以在 `create_team_tools` 里按
    `bootstrap_mode` 减掉（与 plan_mode / persistent 两条减法同处），而不是留一个幂等空转的工具。
    减法只动 leader 集的这一个名字；成员集不变。`rejects_rebuild` / `_reattach_team` 保留给
    `bootstrap_mode="leader"`，本模式物理不可达。该模式只允许与 `dispatch_mode="scheduled"` 组合
    （spec 校验）。

21b. **verify 闸是 dispatch 门控的能力，`update_task` 与 `build_team` 双层执法**（[[F_76]]）。`reviewer` /
    `max_review_rounds` 两个属性只在 `dispatch_mode == "scheduled"` 时进 `update_task` 的 schema，
    描述里的 `{{update_task_verify_gate}}` 槽用**同一个信号**门控——参数与讲这个参数的散文一起出现、
    一起消失。第二层在 `invoke`：偷传（MCP 客户端不过 schema）**报错拒掉，不静默剥离**，且在任何写库
    之前。静默剥离在这里是有害的——leader 会以为验证已开启，然后一直等一个永远不来的裁决。门控的实质
    理由是 autonomous 没有 `TeamScheduler` 唤起验证者，被推进 `IN_REVIEW` 的任务会永久停住并占死
    assignee 唯一的活跃任务名额。**不拆成两个工具类**：两形态 `invoke` 的 209 行里 177 行逐字相同且
    全是有状态行为，按本 spec 的形态判据应走属性级门控（同 `spawn_teammate` 的 fork），不是独立类。
    与不变量 21 不冲突——模式仍由 spec 静态决定，工具只是读它来决定挂不挂这两个属性。

    **`build_team` 的 `enable_task_verification` 走同一道门**：这个开关唯一能开关的东西就是
    verify 闸，而闸只在 scheduled 下存在（三个消费点——`create_task` 的 scheduled 形态剥 reviewer、
    `update_task` 剥 reviewer、`TeamScheduler._reconcile_reviews` 短路——没有一个在 autonomous 下
    可达）。所以 autonomous 时它既不进 schema，`{{build_team_verify_gate}}` 那节散文也一起消失，
    `invoke` 对偷传同样报错拒掉。**scheduled 时返回结果必须回带实际生效值**
    （`data["enable_task_verification"]` + `render_for_llm` 的 `task_verification=`）：spec 天花板会把
    leader 要的 `True` 收窄成 `False`（`effective = spec and (arg if arg is not None else True)`），
    而这个开关**不像 `enable_hitt` / `enable_bridge` 那样撞天花板就 `raise_error`，是静默收窄**——
    回带生效值是 leader 唯一能发现自己没拿到验证闸的通道，否则它会围绕一个不存在的闸去配 reviewer。
    **scheduled 下验证闸属性同样随团队的任务验证生效值门控**（B_20261204_0954）：`create_task`（scheduled 形态）
    的 `reviewer` / `max_review_rounds` 与 `{{create_task_review_fields}}`、`update_task` 的同名属性与
    `{{update_task_verify_gate}}`、`build_team` 的 `enable_task_verification` 与 `{{build_team_verify_gate}}`，
    都在构造期读 `TeamBackend.task_verification_enabled()`，为假即与散文一起消失（`build_team` 此时参数无可选择——
    配置是天花板）。`create_task` / `update_task` 的 `invoke` 对偷传的验证参数在写库前报错拒掉；`build_team`
    保持静默收窄并回带生效值。构造之后才被 `build_team` 收窄的情形仍按原样在写库时剥掉 reviewer。
    成员侧同源：开关为假时工厂减掉 `verify_task`，`view_task` 不提供 `in_review` action（描述槽 `{{view_task_in_review}}`
    与状态过滤说明一起去掉）。成员的值是团队生效值（`team_info`，经 `TeamRuntimeContext.team_task_verification` 在拉起时带入），
    外部 member-scope 连接经 `TeamJoinDescriptor.enable_task_verification` 拿到同一个值。

22. **`send_message` 的 `content` 有硬上限，超限即拒、且提示如何改走文件通道**（F_64）。
    `tool_message.MAX_CONTENT_CHARS`（当前 2000）以**字符**计——不依赖 tokenizer、不按语言
    分支，这个界只需量级正确。校验落在 `_SendMessageBase.invoke` 里、**`_dispatch` 之前**：
    一处覆盖两个形态与全部三条投递路径（unicast / multicast / broadcast），也覆盖不校验
    schema 的 MCP 客户端（`mcp/server.py` 直接 `invoke`）。**这是通道纪律的执法，不是防
    DoS**——提示词说"成型产物落盘、消息只传路径"，但只有拒绝才真正阻止 LLM 把整份报告塞进
    消息；错误文案必须给出可执行的下一步（`write_file` → `.team/` → 重发路径 + 摘要），
    只说"太长"会让 LLM 原地重试或把正文拆成多条消息。
    **没有收件人豁免**——规则约束的是内容形态，不是收件人，`user` 也一样受限（用户经自己的
    助手 agent 读交接文件）。校验因此不看 `to`，是一条纯粹的长度判断。
    上限值同时出现在共用片段 `descs/<lang>/fragments/artifact_handoff_policy.md` 里（片段目录
    不按领域分，见「描述文本路径约定」）——
    让 LLM 事先知道界在哪，省掉一次撞墙往返；`test_tool_message.py` 断言描述里的数字与
    常量一致，防止两者漂移。
23. **把活交给成员的工具，必须先确保成员起来了**（F_84）。注册与拉起分离（`S_05`
    不变量 1），所以"写完就完事"的工具会把活留在一个没人订阅的看板 / 邮箱上。
    autonomous 下有两条这样的交付路径，两条都走同一个入口
    `TeamBackend.autostart_unstarted()`：`send_message`（三条投递路径，写库**之前**
    拉起——成员必须先订阅 bus，MessageEvent 才有人收）与 `create_task`（`add_graph`
    成功**之后**拉起——任务已经在板上，才谈得上有人来领）。该方法持有构造期注入的
    `on_member_started` 回调并自带 leader 门与回调门，**调用方不再各自捎带 spawn 回调**；
    幂等由下层 `startup_member` 的 CAS 保证。
    单播/多播的具体收件人若是 `ERROR` 或 `DORMANT`（F_118），这次定向投递本身构成显式恢复 /
    唤醒请求：写库前经 `wake_member` → `recover_member` 的 `{ERROR, DORMANT}→RESTARTING` CAS 重建 runtime
    （失败回滚到被认领时的原状态）；收件人若是被撒网拉起跳过的 UNSTARTED 任务级成员（B_10，见 `S_05`
    不变量 1），同一个 `wake_member` 经 `startup_member` 拉起它。反方向的闸也在这里：把任务交给一个
    `SHUTDOWN` 成员等于交给没人——`create_task` 的 `_validate_assignees` 与 `update_task` 改派在写库前
    拒绝 `MEMBER_DEPARTED_STATUSES` 里的负责人（共用 `_retired_assignee_error`）：`SHUTDOWN` 提示新建成员或
    改派；`SHUTDOWN_REQUESTED` 不论 lifetime 一律拒绝（leader force 关停休眠类成员也落 `SHUTDOWN`），提示退向
    休眠的等落定后再指派、否则改派；`DORMANT` 仍可指派。`update_task` 只在真的换人时检查（取消、或重复写当前负责人不算），
    检查早于任何编辑落库，被拒时整次调用不留半截修改（B_10）；广播不批量恢复，避免一条泛化消息触发全队 restart storm，
    也**永远不唤醒休眠成员**。成员发出的消息（autonomous 成员与开启成员间通信的 scheduled 成员）
    工具侧拉不起人——成员 backend 没有 spawn 回调——由 leader 的 `MessageHandler._wake_peer_recipients`
    观察事件后按同一规则代为拉起（`TeamBackend.wake_member` / `autostart_unstarted`，F_126 后续修复），
    工具本身保持不变。ERROR / DORMANT runtime 已经退出时，`shutdown_member` 则直接
    CAS 到 `SHUTDOWN` 并清理 stale handle，不发送一个永远不会被消费的 shutdown event
    （DORMANT 仍发布 `MemberShutdownEvent` 供名册刷新，`target_status="shut_down"`）。
    走 `SHUTDOWN_REQUESTED` 正常路径时，事件的 `target_status` 取 `retire_target(lifetime, force)`，
    休眠退场为 `"dormant"`，观察者据此保留该成员。
    两点边界：**scheduled 的 `create_task` 不拉人**（交接归 `TeamScheduler`，工具再插一手
    就是双投递，所以差异由 `ScheduledTaskCreateTool` 这个独立类吸收，不是 `invoke` 里的
    模式分支）；**拉起失败不改变工具的成败**——任务/消息已落库，报失败只会诱使模型重建一遍，
    补救交给 leader round-idle 对账（`S_05` 不变量 1 的第五个触发点）。
24. **`send_message` 的单播 / 广播与多播使用分离参数，schema 不使用 union**（F_109）。
    `SendMessageTool` 的 `to` 固定为 `string`，只承载单个 member_name、`"user"` 或 `"*"`；
    `targets` 固定为 `array<string>`，只承载多播成员列表。两者运行时必须二选一：同时提供、
    同时省略、向 `to` 偷传数组或向 `targets` 偷传字符串都在写消息前拒绝，并返回可执行的字段
    修正提示。唯一宽容：`targets` 恰为单元素数组且（strip 后）等于 `to` 时，意图无歧义，按 `to`
    单播投递，成功结果附一条提醒（`data["note"]`，`render_for_llm` 追加），引导下次只填 `to`；
    多出任何成员仍属歧义、照旧拒绝。`to` 若仍收到 JSON 数组字符串，只识别其错误形状并提示改用 `targets`，不解析代发。
    这样宿主 LLM 不再需要在 `anyOf(string, array)` 中选择序列化分支，也不会把数组二次 JSON
    编码后塞进字符串。`ReportToLeaderTool` 仍只有 `to: enum ["leader", "user"]`，
    schema 不暴露 `targets`，invoke 对 MCP 偷传同样拒绝。多播的全员拒绝、去重、部分失败等
    既有语义全部留在 `_multicast`，只改变入口字段，不改变消息落库和事件投递。

25. **任务内联成员只属调度形态；退场策略是成员属性，退场由调度器请求、成员自落**（F_118）。
    `ScheduledTaskCreateTool` 的任务节点可带 `member` 对象（`member_name` / `display_name` /
    `desc` / `prompt` / `model_name` 与 `spawn_teammate` 逐字相同 + 必填 `lifetime ∈
    {shutdown, dormant}` + 可选 `isolation`（取值同 `spawn_teammate`，只能是 `"worktree"`，经
    `register_teammate` 透传、走同一个 `validate_worktree_isolation` 闸；外部 CLI 内联成员——`cli_agent`
    或外部运行时专家——带 `isolation` 在任何写库前拒绝，同 `spawn_expert`，F_20261022_2319_inline-member-worktree-isolation），与 `assignee` 二选一（同名 `assignee` 宽容放行 + 结果附提醒，见不变量 19）。
    `invoke` 顺序：批内纯校验（承担者冲突、命名模式、
    批内不重名、非 leader、lifetime 合法）→ 把 `member_name` 绑为 spec 的 `assignee` → 既有
    review / reviewer / assignee 校验 → `spawn_member(..., lifetime=)` 落 `UNSTARTED` 行 →
    `add_graph`；图写入失败经 `TeamBackend.delete_unstarted_member`（仓库唯一删成员路径，
    `status == UNSTARTED` 守卫）补偿：删行，并在可演进工作区开启时释放 `spawn_member` 准备的
    成员工作区（`MemberWorkspaceBinder.release` + `delete_if_zero`）、清掉它预热的 cache 字段——
    与 `spawn_member` 互为精确逆操作。两条注册路径共用 `tool_member.register_teammate`
    （card id / mode / options 只在一处推导）。注册与拉起分离不变——内联成员由调度器交接
    拉起（`S_05` 不变量 1）。团队声明了外部 CLI 类型时 `member` 另有 `cli_agent`（与 `expert` 互斥，`prompt` 与本地成员一样可选）
    与 `external_cli` 对象（属性同 `spawn_expert.external_cli`），外部 CLI 内联成员（含外部运行时专家）经
    `tool_member.register_external_cli_member`（与 `spawn_teammate` / `spawn_expert` 共用）登记、带 `lifetime`，
    `delete_unstarted_member` 回滚时一并清掉 `_external_cli_specs` 映射（F_125）。`member` 属性与其描述槽 `{{create_task_inline_member}}` 按
    `team_mode != "predefined"` 一起出现 / 消失（同 `spawn_teammate` 被摘掉的门），偷传在写库前
    拒掉。`TaskCreateTool`（autonomous）**不暴露也不接受 `member`**：schema 里没有该属性，
    `invoke` 在批次纯校验之后、任何 DB 访问之前把带 `member` 的任务报错拒掉（指引先
    `spawn_teammate` 再 `assignee`），而不是静默丢弃——与 `update_task` 对偷传 `reviewer` 的处置
    同一原则（B_04）。形态差异仍由类吸收，不进共享纯函数 `_validate_assignees`。
    **讲内联成员的文案只在 scheduled 形态出现**：`assignee` 的参数描述按形态分命名空间
    （`create_task.task.assignee` 只讲 autonomous；`create_task_scheduled.task.{assignee,member,member.lifetime}`
    讲 scheduled），`shutdown_member` 描述里的 lifetime / DORMANT 一段是 capability 槽
    `{{shutdown_member_lifetime}}`，gate `dispatch_mode == "scheduled"`。
    退场：`shutdown_member` 的终态由成员行 `options.lifetime` 决定（`retire_target`，`S_12`）——
    常规成员落 `SHUTDOWN`，`lifetime=dormant` 落 `DORMANT`，`force=True` 一律 `SHUTDOWN`；终态为
    `DORMANT` 的请求**不发告别通知**（见 `S_22` 不变量 17）；对已 `DORMANT` 的成员再调一次即
    直落 `SHUTDOWN`。`clean_team` 的全员 SHUTDOWN 前置不放宽。
26. **`member_complete_task(note=...)` 落盘，`view_task` 按 dispatch 分 desc_key**（F_118 / D7）。
    `note` 不再只回显给调用者：经 `complete(note=)` / `_submit_for_review(note=)` 写进任务行
    `note` 列，`view_task(get)` 以 `Note:` 行渲染，调度交接模板经 `task.upstream_brief` 交给下游。
    `view_task` 行为不分模式，描述分两份（`_VIEW_TASK_DESC_KEY`：`view_task` /
    `view_task_scheduled`）——调度版不讲 `claim_task` 认领循环与 `claimable` 场景（调度成员没有
    这条路，系统提示词又明令不轮询找活），改为"看别人的任务与 note"。
27. **完成说明拆为 `summary` + `note`，`view_task` 新增 `note` 动作**（F_119）。
    `member_complete_task` 新增可选 `summary`（一句话摘要），与 `note`（完整详情）一并经
    `complete(summary=, note=)` 落行，结果不回显两者；调度模式下结果附"调度器会把结果和摘要转告
    leader，不要另发完成汇报"（判定经 `TeamTaskManager.dispatch_mode`），自主模式与真人分身路径
    不附。`view_task(action='note', task_id=)` 返回 `{view: "note", task_id, title, status, assignee,
    summary, note}`（不含 `content`，独立渲染分支），不截断——是 leader 摘要、上游列表里截断摘要背后
    的全文入口；`view_task(get)` 同时显示 `Summary:` 与 `Note:`。
28. **`claim_task` 完成时写 `summary` / `note`，认领时附直接上游摘要**（F_120）。schema 新增可选
    `summary` / `note`，只在 `status=completed` 时经 `complete(summary=, note=)` 落行；`claimed` 时传入
    则忽略并在结果里提示。认领成功后结果列出本任务**直接上游**（一跳依赖）的完成摘要
    （`message_template.upstream_lines`，与调度模式开工通知同格式）与 `view_task(action='note')` 提示；
    `view_task(get)` 同样附"Upstream deliveries"小节。两种模式下成员都不再用 `send_message` 汇报完成。
29. **团队工具在渐进式工具暴露下始终 DIRECT**（F_123）。`TeamToolRail.init` 在 `add_ability`
    之前对每张卡片（工厂产出 + 追加的 `workspace_meta`）调 `declare_team_tool_direct`：未在构造期
    声明 `exposure`、也未被注册解析过的卡片一律声明 `ToolExposure.DIRECT`；显式声明优先，不改写。
    协作工具是成员的主接口，成员基 spec 带 `ProgressiveToolSpec(enabled=True)` 时只有长尾工具进
    `tool_search`。名单不进 harness 的 `_DEFAULT_DIRECT_TOOL_NAMES`（按 dispatch / role / capability
    变化的集合不硬编码）。外部 CLI / MCP 成员不经 `AbilityManager`，不受此约束。
30. **scheduled 成员可以把正在执行的任务拆成子任务，父任务挂起让出名额**（F_128）。门控是静态 spec
    `TeamAgentSpec.max_subtask_depth`（0 = 关闭，默认），信号只有 `TeamBackend.member_subtasks_enabled()`：
    工厂对非 leader 角色在它不为真时减掉 `create_task`，`TeamPolicyRail` 与 `build_team` 准则披露用同一信号填
    `{{member_subtasks}}` 槽。成员形态 `MemberSubtaskCreateTool`（`_CREATE_TASK_CLASS[("scheduled", "member")]`）：
    - **父任务由工具推出，不是参数**：调用者必须恰好持有一个 `IN_PROGRESS` 任务（`PLANNING` / `IN_REVIEW` 不能拆），
      它就是父任务；`depth(父) + 1 <= subtask_depth_limit()`，否则拒绝。
    - schema 每项 `title` / `content` / `task_id?` / `depends_on?` / `assignee`（必填）。`assignee` 必须是已存在的非
      leader 成员，可以是调用者自己，**不能是在队人类成员**（leader 取消不了人类的任务，与取消级联冲突）。**不提供**
      `member`、`reviewer`、`max_review_rounds`、`depended_by`、`parent_task_id`、`created_by`；偷传任一（按键是否给了值判断，
      只有显式 `null` 视为没传，`{}` / `False` 同样拒绝）在写库前报错拒绝。承担者校验整批三次读取（leader 名、名册投影、
      `live_human_agent_names`），不逐个子任务查库。
    - 一次 `add_graph(..., suspend_parent=父)` = 一次 `mutate_dependency_graph`：子任务落库（`parent_task_id` /
      `created_by` 由工具写）、父任务 `depends_on` 每个子任务、父任务 CAS `IN_PROGRESS → BLOCKED` 并置 `resume_pending`；
      任何一步失败整批回滚。
      挂起的父任务不占活跃名额（不变量 16 的活跃集不含 `BLOCKED`），所以自锁与成员间的名额等待环都不存在；依赖环由
      DAO 环检测拒绝。结果尾附"本轮立即结束"的提示。
    - 子任务全部终态后由调度器恢复父任务（见 `S_22` 不变量 4 / 6 / 7）。leader 侧：`TeamTaskManager.cancel` 取消一个
      任务后**先父后子**依次取消其未终态子任务（整个级联结束后只检查一次任务板是否清空，`TASK_LIST_DRAINED` 至多一次）；`TeamTaskManager.reassign` 拒绝改派有未终态子任务的 `BLOCKED` 父任务
      （不变量 16 里"`BLOCKED` = 有主没开工"的前提对它不成立）。成员改 / 确认 / 取消子任务走不变量 31 的成员版 `update_task`。
    - `view_task` 的 list 行带 `[subtask of #父]`，get 带 `Subtask of:` / `Subtasks:`。
31. **任务版本：修改一定被执行者看到，完成前必须看过最新版本**（F_129，两种调度模式）。
    - leader `update_task` 新增可选 `change_note`（只能与 `title` / `content` 同传，单独传报错），随版本加一落进
      `change_notes`；结果回带新版本号、执行者与送达方式 `delivery`（`pushed` / `notified` / `review_requested` /
      `on_start`，按编辑时的状态），以及会因此过期的未完成子任务。传了 `change_note` 但标题与内容都没变时报错，提示改用
      `send_message`。
    - **完成闸**：`member_complete_task` 与 `claim_task(status=completed)` 在任务 `revision > observed_revision` 时拒绝并给出
      版本差（`r{observed} -> r{revision}`），提示先 `view_task(action=get)`；执行者自己 `view_task(get)` 即推进
      `observed_revision`。别人的 `view_task` 不推进。在队人类成员不受完成闸约束。
    - **成员版 `update_task`**（`MemberSubtaskUpdateTool`，`_UPDATE_TASK_CLASS[("scheduled", "member")]`，与成员 `create_task`
      同一门控 `member_subtasks_enabled()`）：`task_id` + `title?` / `content?` / `change_note?` / `confirm?` / `status?`（仅
      `"cancelled"`）。只能处理**父任务当前执行者是调用者**的未结束子任务（不看 `created_by`、不要求调用者有活跃任务）；
      修改顺带把 `parent_revision` 对齐父任务，`confirm=true` 只对齐不改内容，取消走 `TeamTaskManager.cancel` 的级联。
      `assignee` / `reviewer` / `max_review_rounds` / `add_blocked_by` 按"给了值即拒绝"处理。
    - `view_task`：list 行对相对父任务过期的子任务带 `[stale: parent r{父} / based on r{子}]`；get 带 `Revision:`，
      `Subtasks:` 里过期的标 `[stale]`。
32. **已退场成员不再接活**（B_20261222_1646）。`MEMBER_DEPARTED_STATUSES`（`shut_down` / `shutdown_requested`）里的成员
    不能把任务挂到自己名下。`TeamTaskManager.claim()` 在 role 校验之后拒绝退场的调用者：公共池认领与预指派 `PENDING`
    开工两条路径都在这道门之后，被拒时任务保持原状（公共池任务仍是 `PENDING` 且无负责人，预指派任务仍是
    `PENDING(assignee)`），失败原因带成员名与状态。`_validate_task_owner()` 对被点名的 owner 做同一检查，覆盖
    `start_task` / `reassign` / `add_graph`；`assign` 在幂等复述之后才过这道门——再次点名已在执行闸的任务当前 owner 仍是
    no-op，与 `update_task`「重复写当前负责人不检查」一致；复述之外（新指派，或让同一 owner 名下尚未开工的 `PENDING`
    任务开工）照常拒绝。口径与 leader 侧指派校验（`_validate_assignees` /
    `_retired_assignee_error`，B_10）和调度器跳过退役负责人同源：`DORMANT` 不在集合内，仍可被指派与认领。完成在途工作
    不受影响（`claim_task(status=completed)` 走 `complete()`，不经 `claim()`）。`submit_plan` 的 `PLANNING` 保留路径
    不在这道门内。

## 接口契约

### `create_team_tools` — 唯一工厂入口

```python
def create_team_tools(
    *,
    role: str,
    agent_team: TeamBackend,
    teammate_mode: str = "build_mode",
    dispatch_mode: str = "autonomous",
    model_config_allocator: Callable[[str | None], "Allocation" | None] | None = None,
    exclude_tools: set[str] | None = None,
    lang: str = "cn",
) -> list[Tool]:
    """Build the role-appropriate team tool list and return them wrapped."""
```

参数语义：

| 参数 | 取值 | 行为 |
|---|---|---|
| `role` | `"leader"` / `"teammate"` / `"human_agent"` | 决定基础工具集——分别为 `LEADER_TOOLS` / `MEMBER_TOOLS_BY_DISPATCH[dispatch_mode]` / `HUMAN_AGENT_TOOLS`。其它字符串当作 teammate 走（落入 else 分支）。新增角色必须显式补一个集合常量，不要靠 fall-through。**`passive_human` 故意不在这里**：被动人类成员没有 harness、没有 LLM 工具表，其许可面 `PASSIVE_HUMAN_TOOLS`（`HUMAN_AGENT_TOOLS \| {"claim_task"}`，scheduled 下减 claim_task）由 `interaction/passive_tool_executor.py` 直接消费——透传执行器按 sender 名构造绑定身份的 manager 与工具实例（先例：scheduler 的 `reviewer_tm`、F_26 external client）。见 F_111。 |
| `dispatch_mode` | `"autonomous"` / `"scheduled"` | 任务如何到达成员。选择 `create_task`（与 role 一起：`(dispatch_mode, leader|member)`，F_128）/ `send_message` 的形态、`member_complete_task` 的 desc_key，以及成员工具集。未知值抛 `KeyError`。见不变量 18。 |
| `agent_team` | `TeamBackend` | 后端句柄，所有写操作（`build_team` / `spawn_*` / 任务 / 消息）通过它走，不绕过去直接打数据库或 messager。 |
| `teammate_mode` | `"build_mode"` / `"plan_mode"` | plan_mode 门禁。非 plan_mode 时从 allowed 集合里减掉 `approve_plan` / `submit_plan`，且未启用 team permissions 时也减掉 `approve_tool`。 |
| `model_config_allocator` | `Callable[[str \| None], Allocation \| None]` | leader 的 `spawn_teammate` 调它选 model；不传则 spawn 出来的 teammate 无 allocation，由后端兜底。teammate 不消费。 |
| `exclude_tools` | `set[str]` 或 `None` | **减法**——从该角色 allowed 集合里再减一遍。不存在于 allowed 的名字静默忽略（因为减法对空集是恒等）。 |
| `lang` | `"cn"` / `"en"` | 选语言加载 `_desc`，缺省 `"cn"`。其它字符串走 cn 兜底（`make_translator` 内部 if/else）。 |

返回值：

- 顺序按工厂内 `all_tools` 字典声明序遍历后过滤；调用方不应该依赖具体顺序。
- 每个返回 `Tool` 的 `invoke` 已被 `_wrap_invoke_with_logging` 包过，只加 debug
  日志，返回值是原 `invoke` 的 `ToolOutput`，不做文本映射。

错误语义：

- 构造期 `Translator` 缺 `_desc` 抛 `FileNotFoundError`，缺普通键抛
  `KeyError`——发生在 `t("name")` 这一步，调用方应当让它向上传播，
  不要捕获后退化成"工具不可用"。
- `role` 不是 `"leader"` / `"human_agent"` 时静默走 teammate 分支。
  调用方传 `"leader_x"` 这种拼错名字的字符串拿到的是 teammate 工具集——
  这是工厂当前行为，不是契约保护，调用前应自己校验。
- `agent_team` 必须在调用前 `build_team` 完成；工具实例化只读 `agent_team`
  的属性引用（`task_manager` / `message_manager`），运行期再调后端方法。

### `Translator` 协议

```python
Translator = Callable[..., str]
# t(tool: str, key: str = "_desc", **kwargs: str) -> str
```

- `t(desc_key)` 等价 `t(desc_key, "_desc")`——返回描述文本，`{{slot}}` 已由
  loader 从 `fragments/` 填满（不接受 `**kwargs`）。
- `t(tool, "param_name")` 返回该参数 schema 的描述串。
- `t(tool, "nested.sub")` 用点号表示嵌套 schema 的参数键。
- `**kwargs` 只走 `STRINGS` 的 `str.format_map`（`{key}` 单大括号），**仅用于
  运行时错误消息**（如 `update_task.error_human_agent_locked_edit`）。参数描述
  一律是字面量。两条插值路径不要混：md 用 `{{slot}}`，dict 用 `{key}`。

### 描述文本路径约定

```
openjiuwen/agent_teams/tools/locales/
├── __init__.py                          # make_translator + _desc_index / _load_desc
│                                        #   / _slots_of / _load_fragment (均 @cache)
├── cn.py                                # STRINGS dict (cn)
├── en.py                                # STRINGS dict (en)
└── descs/
    ├── cn/<domain>/<desc_key>.md        # 优先于 STRINGS["<desc_key>._desc"]
    ├── cn/fragments/<slot>.md           # 共享片段，填 <desc_key>.md 里的 {{slot}}
    ├── en/<domain>/<desc_key>.md
    └── en/fragments/<slot>.md
```

`<domain>` 对齐工具实现文件：`team` / `member` / `task` / `message` / `async_task` /
`workflow` / `workspace` / `common`。两种语言的领域布局逐字相同。

- 文件名 = `desc_key`。默认等于工具 `name`（`build_team` →
  `descs/cn/team/build_team.md`）；**同一工具的不同形态各有自己的 key**
  （`send_message_scheduled.md`），由形态类在构造时选定（不变量 18）。
- **领域目录只是给人看的分组，`desc_key` 仍是扁平且全局唯一的命名空间**。解析走
  `_desc_index(lang)`——按语言递归扫一次建 `desc_key → 路径` 索引并缓存，调用方
  永远不写领域前缀，挪动一份描述的归属不需要改任何代码。两份文件同名 → 建索引时
  `ValueError`（否则模型读到哪一份取决于目录遍历顺序）。`fragments/` 不进索引：
  slot 名与 `desc_key` 是两套命名空间，且片段本就跨领域复用。
- Markdown 文件存在即覆盖 dict 中同 key 的 `_desc`。迁移完一条描述后
  **必须**把 dict 里的 `_desc` 项删掉，避免出现两个 source-of-truth。
- 占位符使用 `{{slot}}` 双大括号（`PromptTemplate`），**只允许出现在 md 里**，
  且只能由 `fragments/<slot>.md` 填充。片段是与形态无关的公共散文，可跨工具
  与跨形态复用（`artifact_handoff_policy` 同时服务两个 `send_message` 形态）。
  槽由 loader 从模板自身枚举、强制填满，缺一个就构造期炸（不变量 6）。
- **capability 槽**：描述一个可选能力的槽，由构造工具的一方传
  `t(desc_key, omit={"<slot>"})` 收敛为空串（`spawn_teammate` 的
  `fork_usage`）。omit 名单由调用方显式给出，且必须与塑造 schema 的是同一个
  信号——参数与讲这个参数的散文永远同生同灭（不变量 12）。渲染后统一 strip，
  所以位于文末的槽被省略时不留空行。
- 短描述（参数 / 短 `_desc`）保留在 `cn.py` / `en.py` 的 `STRINGS` 字典，
  不强制迁出去；多行长文本一律落 Markdown。**随场景变化的文案属于 md 槽
  或新 desc_key，不属于插值的 `STRINGS` 值。**

### 角色级工具集合

| 集合常量 | 成员 |
|---|---|
| `LEADER_ONLY_TOOLS` | `build_team`, `clean_team`, `spawn_teammate`, `spawn_human_agent`, `spawn_passive_human`, `spawn_bridge_agent`, `set_member_model`（gate `builtin_models_enabled()`）, `spawn_expert` / `view_experts` / `view_expert_groups`（`EXPERT_TOOLS`，gate 宿主注入的 `ExpertCatalog`）, `shutdown_member`, `approve_plan`, `approve_tool`, `list_checkpoints`（gate `fork_enabled()`，同 `checkpoint`）, `create_task`, `update_task`, `swarmflow`, `async_tasks_list`, `async_task_output`, `async_task_cancel`，以及组织工具 `org_*`（gate 组织运行时，见 S_29） |
| `EXPERT_TOOLS` | `view_experts`, `view_expert_groups`, `spawn_expert`——`LEADER_ONLY_TOOLS` 的子集，未注入目录时整体减掉 |
| `MEMBER_ONLY_TOOLS` | `claim_task`, `submit_plan`, `verify_task` |
| `MEMBER_ONLY_TOOLS_SCHEDULED` | `member_complete_task`, `submit_plan`, `verify_task`, `create_task` / `update_task`（gate `member_subtasks_enabled()`，F_128 / F_129） |
| `SHARED_TOOLS` | `view_task`, `send_message`, `checkpoint`（gate `fork_enabled()`），`workspace_meta`（后者是死条目——不在 `all_tools`，由 `TeamToolRail.init` 单独 append） |
| `HUMAN_AGENT_TOOLS` | `view_task`, `member_complete_task`, `send_message` |
| `LEADER_TOOLS` | `LEADER_ONLY_TOOLS ∪ SHARED_TOOLS`（dispatch-invariant） |
| `MEMBER_TOOLS_BY_DISPATCH["autonomous"]` | `MEMBER_ONLY_TOOLS ∪ SHARED_TOOLS` |
| `MEMBER_TOOLS_BY_DISPATCH["scheduled"]` | `MEMBER_ONLY_TOOLS_SCHEDULED ∪ SHARED_TOOLS` |
| `MEMBER_TOOLS` | `MEMBER_TOOLS_BY_DISPATCH["autonomous"]` 的别名（向后兼容） |

`workspace_meta` 不在以上任何集合里：它由 `TeamToolRail.init` 在
`workspace_manager is not None` 时 **追加**注册（leader / teammate / human_agent
都吃同一份）。Team 场景下 `enter_worktree` / `exit_worktree` 不再作为成员工具追加；
worktree 隔离只通过 spawn 时的 `isolation="worktree"` 由 leader / 宿主创建。

### `teammate_mode` 的精确门禁

```python
if teammate_mode != "plan_mode":
    excluded = {"approve_plan", "submit_plan"}
    if not team_permissions_enabled:
        excluded.add("approve_tool")
    allowed = allowed - excluded
```

- `teammate_mode` 取 `"plan_mode"` 时 leader 拿到计划审批工具，teammate 拿到
  `submit_plan`。
- 其它取值（含默认 `"build_mode"`）剥离计划相关工具；`approve_tool` 在 team
  permissions 开启时保留给 leader 处理成员 ASK 中断。
- human_agent 不受此门禁的实际影响——它本来就不在这些集合里。

### `create_task` 的依赖表示契约（F_55）

`create_task` 的一次调用只有两个使用场景，边的表示方式随场景固定：

1. **批量创建任务图/子图**：批内任务之间的依赖**只用 `depends_on`** 表示，
   目标可以是同批任务（顺序无关，允许前向引用）或看板已有任务。
2. **楔入已有依赖链**：`depended_by` 列出需要等待新任务的**已有**任务——
   这是它唯一的用途。`depended_by` 指向同批任务是同一条边的冗余表示，
   在工具边界直接拒绝（错误信息教调用方改用对方的 `depends_on`）。

实现不变量：

- 整次调用经 `TeamTaskManager.add_graph` 折成**一次**
  `mutate_dependency_graph` 原子事务——全批成功或整体失败，失败时
  `ToolOutput.error` 透传底层真实 reason（环 / ID 冲突 / 引用不存在），
  不允许再出现"三选一猜测文案"。
- 工具边界校验：title/content 必填、批内 `task_id` 不重复、
  `depended_by` 不指向批内任务。存在性 / 环 / 终态拒绝留给 DAO 层。

## 数据结构

### `TeamTool`（基类）

```python
class TeamTool(Tool, ABC):
    async def stream(self, inputs, **kwargs): raise NotImplementedError
    # 子类覆写 core Tool.render_for_llm(self, output: ToolOutput) -> str
```

- 抽象基类。所有团队工具继承它，`invoke` 与 `render_for_llm` 由各子类自己实现；
  基类不提供自己的默认渲染，未覆写时走 core 默认实现。
- 不支持 streaming——`stream` 显式抛，避免被通用调用路径误调用。

### `ToolCard`（每个团队工具构造时填）

| 字段 | 取值 | 说明 |
|---|---|---|
| `id` | `f"team.{name}"` | 全局命名空间。inprocess 下进一步追加 `.{team_name}.{member_name}`。 |
| `name` | 工具短名（`build_team` / `view_task` …） | 跨角色全局唯一；与 Markdown 描述文件名一一对应。 |
| `description` | `t(name)` 返回值 | 不允许硬编码字面量。Markdown 文件优先。 |
| `input_params` | JSON Schema | 所有 property `description` 也走 `t(name, "<param>")`。 |

### 工具内部 → 后端的依赖

工具不直接持 `TeamDatabase`：

```
BuildTeamTool          → TeamBackend
CleanTeamTool          → TeamBackend
SpawnMemberTool        → TeamBackend (+ model_config_allocator)
ShutdownMemberTool     → TeamBackend
ApprovePlanTool        → TeamBackend
ApproveToolCallTool    → TeamBackend
ListMembersTool        → TeamBackend
TaskCreateTool         → TeamBackend.task_manager (+ autostart_unstarted()，autonomous 专有)
ScheduledTaskCreateTool→ TeamBackend (task_manager + member_exists 校验 assignee)
UpdateTaskTool         → TeamBackend (+ task_manager 通过 backend 取)
ViewTaskToolV2         → TeamTaskManager
ClaimTaskTool          → TeamTaskManager
MemberCompleteTaskTool → TeamTaskManager
SendMessageTool        → TeamMessageManager (+ TeamBackend roster check + autostart_unstarted())
ReportToLeaderTool     → TeamMessageManager (+ TeamBackend.resolve_leader_member_name()：投递时把 "leader" 角色词解析成真实名，读 team_info DB 行并缓存；team 行缺失则 to="leader" 在 invoke 时软失败，非构造期)
ScheduledPeerMessageTool → SendMessageTool 的全部依赖 (+ TeamBackend.resolve_leader_member_name()：to / targets 里的 "leader" 角色词同上解析，F_126)
```

事件发布与状态迁移由 manager 集中负责；工具只是把入参打包后转发给
manager / backend。新增工具如果发现"我得绕过 manager 直接写表"，
说明 manager 缺方法——补 manager，不要在工具里偷偷打数据库。

### `TeamBackend.on_team_cleaned` — `clean_team` 成功回调契约

`TeamBackend.__init__` 接受一个 keyword-only 可选参数
`on_team_cleaned: Callable[[], Awaitable[None]] | None`。语义固定：

- **仅在 `clean_team()` 成功路径触发**：成功日志 + `TeamCleanedEvent` 发布之后、
  `return True` 之前。early `return False`（成员未全部 SHUTDOWN）**不触发**——
  那条路径团队没被清理，round 也不结束。
- **best-effort**：回调抛异常只 `team_logger.error`、不上抛——一个接线 bug 不能
  把一次成功清理倒灌成工具错误。
- **接线方**：`AgentConfigurator.setup_team_backend` 从 `setup_infra` 透传，
  `TeamAgent` 注入 `_mark_team_cleaned`，在 leader 本轮内同步把
  `TeamAgentState.team_cleaned` 置位，供 `StreamController` 在 round-end 关流。
  对每个角色都接线，但 `clean_team` 是 `LEADER_ONLY_TOOLS`，回调只可能在 leader
  上触发。详见 F_10 / S_02。

### 静态注册表是新工具的唯一注入路径

```python
all_tools = {
    # build_team also discloses the leader's collaboration policy (F_76), so it
    # takes the assembly parameters that decide which variant to render.
    "build_team": BuildTeamTool(
        agent_team, t,
        language=lang, lifecycle=lifecycle,
        teammate_mode=teammate_mode, team_mode=team_mode, dispatch_mode=dispatch_mode,
    ),
    "clean_team": CleanTeamTool(agent_team, t),
    ...
}
```

新增工具的步骤是固定四件事：

1. 在对应领域文件写 `XxxTool(TeamTool)` 子类；`ToolCard.id="team.<name>"`。
2. 在 `create_team_tools` 内的 `all_tools` dict 加一条。
3. 把名字加到 `LEADER_ONLY_TOOLS` / `MEMBER_ONLY_TOOLS` /
   `MEMBER_ONLY_TOOLS_SCHEDULED` / `SHARED_TOOLS` / `HUMAN_AGENT_TOOLS` 里需要它的
   那个集合（互斥，不重复加）。
4. 写 `_desc`：长描述放 `locales/descs/<lang>/<domain>/<desc_key>.md`（领域目录对齐它的
   实现文件），参数串放 `locales/<lang>.py`。两边语言都补齐——不允许只补 cn。

给**已有工具**加一个形态（不是新工具）时是另外四件事：

1. 让两个形态共享代码——**先问共享的是数据还是行为**。共享纯数据 / 纯函数（schema 构造、
   批次校验）就抽模块级函数、两个类各写自己的 `invoke`（`create_task` 走这条）；共享一坨
   有状态的投递 / 执行行为才抽 `_XxxBase(TeamTool, ABC)`、差异点声明成抽象方法
   （`send_message` 走这条）。不要默认上基类。
2. 两个类各自声明 schema 与 `desc_key`；`ToolCard.id` / `name` **保持不变**。
3. 在 `tool_factory.py` 的形态表里登记；`all_tools` 那一行改成查表构造。
4. 补 `descs/<lang>/<domain>/<新 desc_key>.md`（cn + en）；公共段落抽成 `fragments/<slot>.md`
   给两个形态共用；只为新参数加 `STRINGS` key，其余复用原 `tool.*` 命名空间。

无论哪条路，`tests/.../test_tool_variants.py::test_every_toolset_assembles` 的
笛卡尔冒烟都会替你抓住漏写的语言 / 片段 / key。

没有"动态注册表"。`exclude_tools` 是减法，不是注入口；想新增能力请走
上面四步，不要走 `kwargs`、不要 monkey-patch、不要在 `TeamToolRail`
追加除 workspace 之外的工具（workspace 有明确的子系统归属）。

## Goal 模式下的任务工具

团队配置 `TeamAgentSpec.member_goal` 后，本地运行的 teammate 的任务工具受 `TeamGoalRail` 约束
（工具本身的 schema、`invoke` 与返回文本不变），见 `F_20261110_1922_team-goal-mode`：

- `claim_task(status="claimed")` 成功后，被认领的任务成为该成员的 goal。失败的认领不立项。
- `claim_task(status="completed")` 与 `member_complete_task` 在目标任务正是成员的 ACTIVE goal 时，先经
  评估再执行。评估不通过：工具不执行、任务保持 `in_progress`，模型收到的工具结果是拒绝文案
  （证据 + 剩余工作）；评估通过或评估器给不出结论：工具照常执行，成功后 goal 关闭。
- `strategy="agent_report"` 下评估即采信成员的提交，等价于没有闸。
- 提交时任务是本人名下的 `in_progress` 任务但还没有 goal（未经认领而开工：调度器 `start_task`、计划批准，
  且在同一轮内做完），闸先为它立项再评估——本人名下进行中任务的提交一律过闸。
- 提交的任务不是本人名下的进行中任务、或其 goal 已被评估为完成时不评估。
- 经 MCP 调用同一批工具的外部 CLI 成员没有这条 rail，行为不变。

`spawn_teammate` 多一个属性级门控的可选布尔参数 `goal`（gate `TeamBackend.member_goal_enabled()`，
即 `member_goal` 已配置）：省略为跟随团队默认（开），`false` 让该成员不进 goal 模式，值写入
`TeamMember.options.goal`。门控关闭时该属性不在 schema 中，传入即在建成员行之前报错；与 `cli_agent`
同时传入也报错。

## 与其它 spec 的关系

- **`prompts/` 子系统**：分层契约——工具描述写"操作过程 / 调用顺序 /
  反模式"，系统提示词写"角色身份 / 决策原则 / 状态迁移"。两边 i18n 走
  各自的 `locales/`，不互通。新增长文本前先判断归属，再选目录。
- **`rails/team_tool_rail.py`**：`TeamToolRail` 是工厂的唯一调用方，
  也是 `workspace_meta` 的追加挂载点。`TeamToolRail.init` 与本工厂的
  契约：必须用关键字参数透传 `role` / `teammate_mode` / `lang`，
  不允许 rail 自行重写工具集合。
- **`agent_teams/i18n.py`**：运行时硬编码字符串（dispatcher 通知、
  默认 desc 等）走 `t(key)` 这一组；本规约的描述文本是另一条路径。
  两者读不同的源，不要把工具描述塞进 `i18n.py` 的 `STRINGS`。
- **`schema/task.py` / `schema/team.py`**：工具返回的结构化 `data` 必须
  来自 schema 层的 Pydantic 模型（`TaskSummary` / `TaskDetail` /
  `TaskListResult` / `MemberOpResult` / `TaskCreateResult` /
  `TaskOpResult`），不允许在工具里现场拼裸 dict。工具 → manager 的
  批量创建入参 / 出参也是 schema 层模型（`TaskGraphSpec` /
  `TaskGraphResult`）。
- **`runtime/`**：`Runner.resource_mgr` 是工具注册的下游消费者；
  `qualify_team_tool_ids` 在 inprocess 下扩展 ID 命名是为了不冲突，
  不要在 runtime 层另立解析规则——所有 `team.` 前缀的认知都在这条
  spec 里定义。
