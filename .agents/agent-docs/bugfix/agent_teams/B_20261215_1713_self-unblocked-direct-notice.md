---
title: 依赖任务解锁后完成者自身收不到任何投递，汇总任务永停 pending（case 0337 trace 证据）
author: zhanglongmin
author_email: zhanglongmin@huawei.com
id: B_20261215_1713_self-unblocked-direct-notice
type: B
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/tools/task_manager.py
- openjiuwen/agent_teams/tools/tool_task.py
- openjiuwen/agent_teams/agent/team_agent.py
- openjiuwen/agent_teams/i18n.py
- tests/unit_tests/agent_teams/tools/test_claim_task_completion.py
- tests/unit_tests/agent_teams/test_team_agent.py
designs: []
design_note: 方案在缺陷分析对话中与用户确认：完成解锁指派自己的任务时经 deliver_input 直达提醒；不动 _filter_self 不变量、不经 mailbox、不做成员 finish 后查板兜底。无独立 D。
---

# 依赖任务解锁后完成者自身收不到任何投递，汇总任务永停 pending

## 现象与影响

jiuwenswarm-web 2026-12-15 dailybuild 用例 `0337 / level0 test_work_team_032 执行事件(event kind)`（2026-12-14 19:51–20:00）：leader 建 3 个任务——`count-1`→reporter-1、`count-2`→reporter-2、`roll-call-summary`→**reporter-1，depends_on=[count-1, count-2]**。19:52:12 两个报数任务先后 completed，`TASK_UNBLOCKED` 事件照常发布（trace 可见 `Task roll-call-summary unblocked (all deps resolved)` / `Unblocked 1 tasks`），但解锁的汇总任务**从未被派发**：reporter-1 于 19:52:13 输出收尾文本后 idle，全员 19:52:19 静止，后端零 LLM / 零工具调用持续 444s，用例 `[STALLED]`。汇总任务永停 pending，回合永不自然收尾。

trace 侧证据链（完整日志目录 `root_192_168_1_91/shard-1/test-logs/060_执行事件...`）：

- create_task 原始入参 JSON：`"assignee": "reporter-1", "depends_on": ["count-1", "count-2"]`——assignee 确实给了 reporter-1。
- otel span（`agentteam.task.id = roll-call-summary`）：`task.assignee = reporter-1`、`task.status = unblocked`——事件发布正常。
- 三个 kernel 都注册了 `task_unblocked -> on_task_board_event` 回调（runtime log 692 / 1228 / 1304 行）。
- 19:52:12 之后全部 trajectory observation 归属 team-leader；reporter-1 无新 turn；llm.log 最后一次调用 19:52:15.9；sys_operation 最后一次文件操作 19:52:13；`roll-call-result` 产物从未出现。

## 根因

三层叠加，前两层是 B_20261203_1742 已记录的同型死区，第三层是本次 trace 新证实的事实：

1. **事件层死区（既有）**：`TASK_UNBLOCKED` 由完成者所在进程发布，完成者自己的 kernel `_filter_self` 丢弃自发事件；reporter-2 收到但任务有 assignee、对它不可认领（看板筛空不唤醒）；leader 收到但 F_121 规定「已有 assignee 的 unblocked 纯进度、不唤醒 leader」。三方都不动。
2. **补偿文案失效（本次证实）**：B_20261203_1742 的修复把解锁事实渲染进 `claim_task(completed)` 的工具结果（`unblocked_lines`）——trace 证明该文案**确实送达**了 reporter-1 的上下文（`本次完成解锁了以下任务（已可开始/认领）：- roll-call-summary · 汇总报数结果（1/2/3） · reporter-1`），但 DeepSeek-V4.1-Flash-1017 在下一轮**零 reasoning、零 tool call**，直接输出「我的报数是 1……任务已完成」收尾。系统提示词 teammate 规则 6（加粗的「手头无进行中的工作时，停下来等待——系统会在新任务就绪时主动通知你」）压过了工具结果里的一句 nudge。B_20261203 把「真实模型对新事实文案的跟随效果」列为未验证项，本次全量回归给出的答案是：该模型不跟随。
3. **无兜底**：stale sweep 默认 `stale_claim_idle_timeout=600s`，用例 444s 即 STALLED，等不到自催。

## 修复决策

**把「完成者 == 被解锁任务 assignee」场景的最后一公里从模型自觉收回框架**：`TeamTaskManager` 新增 `set_self_unblocked_listener`；`_handle_unblocked_tasks` 在发布事件后，对 `assignee == self.member_name` 且仍为 `PENDING` 的解锁任务调用该 listener。宿主 `TeamAgent._setup_agent` 末尾注入（autonomous 且角色为 coordinated member 或 BRIDGE_AGENT）：listener 闭包渲染 `t("dispatcher.task_unblocked_to_self")` 的指名提醒（含 task_id / title / claim 指引），经 `self.deliver_input(render_event(kind="task-unblocked", body=...), use_steer=False)` 直达本成员。提醒文案刻意**来源中立**（「以下指派给你的任务已解除全部依赖」，不归因完成者）：`verify_task(pass)` 路径同样触发该通知，收到它的 reviewer 不是完成任务的 author，归因式「你刚完成的任务」与事实不符——检视阶段指出后修正。

通道选型的关键理由：

- **不经 mailbox**：提醒是输入投递不是成员间消息，不写消息表、无读状态、不参与 `is_team_completed` 的未读判定，不污染邮箱语义。
- **`use_steer=False` 的时序恰好正确**：listener 在 `claim_task(completed)` 工具执行期内触发，此时成员的收尾 round 还在飞——`deliver_input` 把提醒排进 follow-up 队列，成员 finish 后立即读到、开启新 round 认领汇总任务。不打断、不丢。
- **触发点放 `_handle_unblocked_tasks` 而非仅 `complete()`**：cancel_all / reset / reassign 等所有解锁路径统一覆盖；对成员而言「名下 pending 任务解锁了」不关心来源。BLOCKED→PENDING 单次跃迁保证无重复投递。
- **角色与模式 gate 在装配期**（维度 5）：覆盖全部「可为 assignee 且自主认领/完成任务」的角色——`ctx.role.is_coordinated_member`（TEAMMATE + EXTERNAL_CLI，三方 CLI 成员的 TeamAgent 与 leader 同进程构建，其 runtime 的 `send` 带同款 follow-up 语义）加 BRIDGE_AGENT。其余角色各有既有通道或不可能命中：leader 永不为 assignee（autonomous 的 create_task 拒绝 leader assignee）；live human（HUMAN_AGENT / PASSIVE_HUMAN）的就绪任务由 `_start_human_assigned_task_if_ready` 自动 start（PENDING 过滤天然跳过，告知走 HITT 控制者通道）；HOST_MANAGED 不能被指派任务（assign 校验拒绝）；swarmflow WORKER 从不认领。scheduled 模式由 scheduler 的 start+handoff 通道覆盖（B_20261203 拒绝备选已确认无死区），注入即双投递。初版曾误写 `role in (TEAMMATE, BRIDGE_AGENT)`，漏掉 EXTERNAL_CLI——恰是 `TeamRole.is_coordinated_member` docstring 警告的「用 ==TEAMMATE 当参与成员代理判断」错误模式，检视阶段修正。
- **listener best-effort**：失败仅记 warning，不影响 complete 的结果与事件发布。
- **迟到提醒的冗余消除（检视后补强）**：两道机制把「提醒到达时模型已基于工具文案认领/做完」的确认轮从「必发一轮」压到近零。其一，`_notify_self_unblocked_tasks` 投递前对快照行逐个 re-fetch，只渲染仍为 PENDING 且 assignee 仍是自己的任务（listener 在工具执行栈内触发，模型基于文案的动作必然晚于它，re-fetch 时任务尚未被自己认领——被过滤掉的只有并发的改派/取消）。其二，`claim()` 的幂等分支从仅 IN_PROGRESS 扩到 COMPLETED / IN_REVIEW（assignee 是自己时静默成功），且**携带事实返回**（`already` / `assignee` / `status`）——`ClaimTaskTool` 幂等路径不拼假 status_change，渲染层按事实分派三段文案（already completed / in review / in progress，均点名 assignee + no action needed）。`claim` 幂等是公共语义：stale sweep、看板 nudge、verify steer 等一切迟到「去认领」指令同受益；「assignee 是别人」的既有 fail 文案（`already claimed by <owner>`）与「无主非 PENDING」的状态拒绝文案共同构成完整分流矩阵。
- **通知整体 best-effort（二轮检视补强）**：re-fetch 连同 listener 调用一起包进 try/except——通知子系统运行在 `complete()` / `verify_task()` 的已提交侧，读失败必须降级为「无通知」（`TASK_UNBLOCKED` 事件已发出，成员仍有事件通道兜底），而不是把成功完成的操作在工具结果里表现成异常。检视原判「会把已完成操作变成异常」经追踪修正：`AbilityManager.execute` 会把工具异常转成错误 `ToolMessage` 回给模型（不中断 round），真实后果是「任务实际完成但模型收到报错」的误导 + 一轮浪费，非状态破坏；但 best-effort 承诺覆盖通知全部开销的正确性不变。

**拒绝的备选**：

- **继续加码提示词 / 工具文案**：本次 trace 证明文案已送达而模型不跟随；「系统会主动通知你」的承诺必须由框架兑现，不是更响的 nudge。
- **mailbox 模板消息（仿 `passive_task_assigned`）**：污染邮箱——混入成员间通信信道、需要管读状态、影响完成判定的未读检查；且框架提醒对 `is_team_completed` 应当透明。
- **修 `_filter_self` / 事件路由**（B_20261203 已拒绝的同款）：触碰全部 board 事件语义的自唤醒防护，侵入面大。
- **成员 finish 后本地查板兜底**（转 idle 时对名下 pending 任务主动提醒）：与 stale sweep 的 PENDING fallback（600s）语义重叠，可日后按需收敛，本次不做。

## 回归证据

- 环境：Windows 11 本地、仓库 `.venv`（补装 `opentelemetry-exporter-otlp-*`，worktree venv 缺 observability extra 属环境差异）、pytest。
- `tests/unit_tests/agent_teams/tools/test_claim_task_completion.py`：17 passed（9 原有 + 8 新增——self-assign 解锁触发 listener 且任务为 PENDING、他人/无主解锁不触发、listener 抛异常 complete 仍成功、i18n 双语渲染 + `render_event` 包装含 task 行与 claim 指引、re-fetch 过滤已取消的解锁任务、claim 幂等带事实返回 + 工具层渲染 already completed 文案、claim 对 IN_REVIEW 任务的幂等与 already-submitted-for-review 文案）。
- `tests/unit_tests/agent_teams/test_team_agent.py` 新增角色 gate 用例：EXTERNAL_CLI 成员（payload 手工构造，该角色不经 `TeamMemberSpec`）注入 listener；leader 不注入、scheduled teammate 不注入；listener 接线用例断言投递内容为 `<team-event kind="task-unblocked">` 包装且 `use_steer=False`（follow-up 队列，不打断在飞 round）。
- 回归面：tools 全目录 + coordination / team_agent / messager / message_manager / message_template / message_handler_render 共 **716 passed**；扩展到 `tests/unit_tests/agent_teams/`（排除 `cli/`，其 `prompt_toolkit` 为环境缺失的可选依赖）**5051 passed, 35 skipped**，7 个 failed 经 stash 基线对照确认先于本次改动存在（review worktree 环境既有问题，与本修复无关）。
- 修复过程中的自查教训：首次 Edit 误将 `_setup_agent` 尾段吞入新方法体内导致 coordination kernel 不建立、70 个 coordination 用例失败——已修正（方法定义移至 `_setup_agent` 末尾调用之后），并以此为戒复核了全部 diff。
- 未验证：真实模型（DeepSeek-V4.1-Flash-1017）对直达提醒的跟随效果属模型侧行为，需 jiuwenswarm 侧换含本修复的 agent-core 构建重跑 case 0337 / swarmflow_017 确认；本仓单测只覆盖投递机制与文本事实。

## 防错模式

B_20261203 的模式在此反向再次验证并强化：**当事实只存在于自发布事件里、而自事件必被 `_filter_self` 过滤时，"渲染进工具结果"只解决了"送达"，不解决"驱动"——框架性事实必须配套框架性投递（新的输入 round），不能停在建议性文案。** 新增事件消费点时先问两句：发布者本人需要知道吗？需要的话，光有工具文案够吗（是否需要驱动下一轮）？

## 遗留与后续

- `verify_task` pass 与 `member_complete_task`（scheduled）路径：前者 author 由他人发布的 `TASK_VERIFIED` 唤醒（非自发、不被过滤），后者归 scheduler 通道，均无死区，不改（与 B_20261203 结论一致）。
- jiuwenswarm 侧以含本修复的构建重跑 `case 0337` 与 `test_teammate_swarmflow_017`，验证模型对直达提醒的跟随；关联 issue [openJiuwen/agent-core#2795](https://gitcode.com/openJiuwen/agent-core/issues/2795)（上游用例 [jiuwenswarm#8484](https://gitcode.com/openJiuwen/jiuwenswarm/issues/8484)）的最终关闭以此为准。
- 成员 finish 后本地查板兜底（提前 stale sweep 的 600s）留作后续按需评估。
- **未修复版本上的复现是概率性的**（2026-12-15 本地复证）：同任务图（assignee 后完成、死区形状 100% 命中）、同模型（DeepSeek-V4.1-Flash-1017）、同一条工具文案，本地一次复跑模型 reasoning 直接点名「Now summary-task is unlocked and assigned to me. Let me view it and claim.」并完成——补偿文案这次救了场，0337 那次没有。同配置同文案一活一死，把「最后一公里押在模型自觉上，成败是采样概率不是契约」这一点坐实；也意味着 jiuwenswarm 重跑 0337 时单次变绿不能证明修复生效，需看成员 round 是由直达提醒（`<team-event kind="task-unblocked">` 输入）还是工具文案驱动。
