---
title: 任务完成提示未携带解锁事实，依赖任务受益人为完成者时无人认领（agent-core#2502 / jiuwenswarm#7657）
author: zhanglongmin
author_email: zhanglongmin@huawei.com
id: B_20261203_1742_complete-unblocked-facts
type: B
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/message_template.py
- openjiuwen/agent_teams/tools/task_manager.py
- openjiuwen/agent_teams/tools/tool_task.py
- openjiuwen/agent_teams/tools/locales/cn.py
- openjiuwen/agent_teams/tools/locales/en.py
- tests/unit_tests/agent_teams/tools/test_claim_task_completion.py
designs: []
design_note: 方案在缺陷分析对话中与用户确认（完成返回携带解锁事实；不动事件路由与 _filter_self 不变量；不动系统提示词），无独立 D。渲染形态对称复用 F_120 的 upstream 模式。关联 issue：agent-core#2502（https://gitcode.com/openJiuwen/agent-core/issues/2502）、jiuwenswarm#7657（https://gitcode.com/openJiuwen/jiuwenswarm/issues/7657）。
---

# 任务完成提示未携带解锁事实，依赖任务受益人为完成者时无人认领

## 现象与影响

jiuwenswarm 0.2.10 dailybuild 全量用例 `test_teammate_swarmflow_017`（「会话里同时存在普通任务与编排时普通任务不会被编排」，集群模式）：analyst（teammate，DeepSeek-V4.1-Flash-1017）完成普通任务 `analyst-normal-1` 后，`claim_task(status=completed)` 工具结果中的完成提示 "Task completed. Call view_task now to find your next available task."（tool_task.py `render_for_llm`）未驱动模型查看任务板，被该完成解锁的编排任务 B 无人认领，会话静默 9.5 分钟直至用例 600s 超时。OTel trace 显示模型零工具调用、零思考展开，直接输出 341 字总结，结尾「接下来我会等待下一个任务」。基线对照：同用例同提示（两构建 diff 为空），teammate 为 Qwen3.8-Flash 时会 `view_task` → `claim_task` 认领刚解锁的任务，用例通过。

影响面：自主认领模式下，「依赖任务的受益人 == 解锁它的任务的完成者」的任何任务图（上下游同属一员、或完成者不知道板上有新可认领任务时），完成者会忠实进入等待，事件唤醒与兜底（stale sweep，默认 `stale_claim_idle_timeout` 600s）均无法在合理窗口内救场。

## 关联设计与当前契约

无独立 D。当前契约依据：

- **F_120**（`claim_task` 领取结果附直接上游交付摘要）：本次修复是它的对称补全——claim 带上游交付、complete 带下游解锁，两半共用「事件层已有的事实经工具结果直达执行者」的模式。
- **`S_03` 协作协议 / kernel `_filter_self`**（kernel.py）：自事件自过滤是既有不变量（防自唤醒、防 leader 对自发 `TASK_CREATED` 重复决策），本修复不改它。`tool_swarmflow.py` 用非成员 `sender_id` 绕过自过滤是局部先例，不是普适改法。
- **teammate 系统提示词**（`teammate_policy.md` Notification Mechanism 节、`dispatch_autonomous_teammate.md`）：教模型「无活则停下等待、系统会通知、不要轮询」。这是模型选择等待的契约层来源，本修复不动提示词。

## 根因与修复决策

三层因果叠加：

1. **解锁事实止步于事件层**：`TeamTaskManager.complete()` 内部已知本次完成解锁了哪些任务（`unblocked_tasks`），但 `TaskOpResult` 不携带，`ClaimTaskTool.render_for_llm` 对完成路径只输出无事实的固定文案。
2. **自过滤掐断解锁通知**：`TASK_UNBLOCKED` 事件由完成者所在进程发布（`sender_id` = 成员名，messager publish 补 stamp），完成者自己的 kernel `_filter_self` 将其丢弃——「完成解锁的人 == 该被唤醒的人」时，事件通知永远到达不了。
3. **提示词教模型等待**：模型上下文中没有「B 已解锁」这一事实，「no claimable tasks」在其认知里为真（上次看板时 B 还是 blocked），于是忠实执行 teammate 契约的等待条款。系统提示词承诺的「系统会通知你」恰在此场景落空；空 nudge 单枪匹马对抗四条加粗等待规则，输了。

**修复**：`complete()` 把 `unblocked_tasks` 的轻量投影（task_id / title / assignee）放进 `TaskOpResult.data`（F_62 已为该字段立过「操作事实供工具层渲染」的先例，零 schema 改动）；`ClaimTaskTool.invoke` 取出后经 `message_template.unblocked_lines` 渲染进 `ToolOutput.data`；`render_for_llm` 完成分支在 nudge 之前插入解锁事实节（i18n 键 `claim_task.unblocked_header`，cn/en 双语）。无 assignee 的解锁任务渲染为 `unassigned (claimable)`，指派给完成者本人的渲染其成员名——后者正是 issue 场景（A、B 同属一员）需要的最强驱动事实。无解锁时文案逐字不变。

**拒绝的备选**：

- **修事件路由**（`TASK_UNBLOCKED` 用非成员 sender 发布，仿 `tool_swarmflow.py:783`）：触碰 `_filter_self` 不变量，波及全部 board 事件语义（自唤醒、leader 重复决策防护），侵入面大。
- **改系统提示词**（给等待条款加「刚完成任务除外」例外）：提示词侧收敛是 issue 记录的另一方向；且事实不进上下文，改措辞只是让空 nudge 更响。
- **同步改 `member_complete_task`（scheduled）**：调度模式下解锁后由 `TeamScheduler` 驱动 `start_task` + 交接消息，无死区。
- **同步改 `verify_task` pass 路径**：author 由 verifier 发布的 `TASK_VERIFIED` 唤醒（非自发事件，不被过滤），无死区。

## 回归证据与适用范围

- 环境：Windows 11 本地、仓库 `.venv`、pytest；worktree 修改后全绿。
- `tests/unit_tests/agent_teams/tools/test_claim_task_completion.py`：9 passed（6 个原有 + 3 个新增——`test_complete_lists_unblocked_dependents`（无主解锁渲染 + claimable 标注 + 保留 nudge）、`test_complete_lists_unblocked_dependents_assigned_to_self`（指派给自己的场景 + cn 文案）、`test_complete_without_unblocked_keeps_plain_guidance`（无解锁回归保护））。
- 回归面：`test_tool_task.py` + `test_task_manager.py` + `test_locales_variants.py` + `test_tool_variants.py` 共 232 passed；`test_message_template.py` + `test_message_handler_render.py` 共 29 passed。
- 未验证：真实模型（DeepSeek / Qwen）对新事实文案的跟随效果属模型侧行为，需 jiuwenswarm 侧换新 whl 全量回归 `test_teammate_swarmflow_017` 确认；本仓单测只覆盖文本事实的正确性。

## 防错模式与资料同步

模式（与 F_120 同源，本次反向再次验证）：**当事实只存在于自发布事件里、而自事件必被 `_filter_self` 过滤时，工具结果是唯一保证到达该成员的通道——事件层已有的数据应同时透传到工具结果渲染。** 新增事件消费点时先问一句「发布者本人需要知道吗」，需要则必须走工具结果/数据透传，不能只发事件。

资料同步：本 B 文档；`complete()` / `render_for_llm` docstring 与 `TaskOpResult` 用法注释已随代码更新。S_08 工具契约表未逐行改（`claim_task` 行为描述粒度未到「完成附解锁清单」，检视阶段判断是否需要补一句）。

## 遗留与后续

- `verify_task` pass 与 `member_complete_task` 路径确认无死区（见拒绝备选），不改；若后续调度/verify 侧出现同型问题再评估。
- 系统提示词侧的「强化完成后先 view_task」收敛（issue 处置建议之一）未做，属另一方向。
- jiuwenswarm 侧需以含本修复的 agent-core 构建重跑 `test_teammate_swarmflow_017`，验证模型对新事实文案的跟随；关联 issue #7657 的最终关闭以此为准。
