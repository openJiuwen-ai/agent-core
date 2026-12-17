# 自主验收改造开发指导

| 项 | 值 |
|---|---|
| 类型 | feature |
| 编号 / slug | F_90 / review-envelope |
| 日期 | 2026-12-16 |
| 状态 | 待检视。编制拆分与送审信封已落地；偏差见「实际实现」 |
| 作者 | liutao_1998 |
| 范围 | 自主模式：默认席人设由服务端在 spawn 时写入；送审消息按验收人分两档；编制和验收写在 Leader 流程，不写进 `build_team`，也不新增团队行字段 |
| 测试基线 | 2026-12-16：`test_topology_and_verifier_baseline.py`、`test_review_delivery.py`、`agent/test_mode_handlers.py`。V-09 冷恢复重读、V-10 空 reviewer 未单列新用例 |
| 前序 | [[F_59]] [[F_87]] |
| 不改 | 调度模式；`verify_task`；谁写入 `task.reviewer`；不自动 spawn；不自动填写 `reviewer`；不新增送审表；不把条文放进 Accel；不在 `build_team` 上新增编制或场景参数 |

## 已确认的四条

1. 默认席（成员名等于 `contract-verifier`）的验收条文由服务端在 `spawn_teammate` 时写入成员 `prompt`。`build_team` 不返回 `verifier_spawn_recipe`，也不返回这份 `prompt`。
2. `USER_REQUEST.md` 只在送审消息里出现，内容以发出这一次时读到的文件为准。消息给出完整的用户原话路径和契约文件路径。正文里的条文和用户原话都有字数上限，超出则截断，并写明已截断。路径本身不截断。
3. skill 验收角色和预置花名册成员：送审消息带「仅限当前 `task_id`」+ `temp_verifier.md` + 当时的用户原话。`temp_verifier.md` 不写常驻席身份。超过上限时截断，需要续读时才写出该文件路径。
4. 默认席的送审消息只补任务号、轮次、用户原话，以及任务卡上【验收规格路径】在送审时的读取结果。没有该小节则不写。不再贴第二份条文。
5. `build_team` 去掉 `topology`，选型句子挪到 Leader 流程。送审正文和用户原话的读取时机按第 2、3、4 条一起改。不改 `verify_task`，不改调度模式的临时验收。`contract_verifier.md` 的人设仍是不实现、不改交付文件。`fail` 只表示产物不符合用户原话或规格路径，或规格路径列了却读不到。产物已符合用户原话时直接 pass；自主模式的 pass 不保留 feedback。`USER_REQUEST.md` 落盘前去掉协作说明。版本控制关闭且基准文件不在验收员工作区时，送审消息写明基准未同步，不要据此 fail。

默认席和其余验收人的区分只有成员名：`is_contract_verifier`，即等于 `CONTRACT_VERIFIER_MEMBER_NAME`（`"contract-verifier"`）。`task.reviewer` 仍只是名字列表。

## 实际实现

`build_team` 不返回 `verifier_spawn_recipe`，也不新增 `topology` 列。成员名正好是 `contract-verifier` 时，`SpawnTeammateTool.invoke` 用 `contract_verifier_prompt(language)` 覆盖传入的 `prompt`。工具说明不重复这条，避免和代码两处约束。`language` 只加在 `spawn_teammate` 上，用来按团队语言装人设，不是建队参数。

派单提示各模式共用，不在正文里教模型辨认团队类型，也不写 `spawn_teammate(member_name="contract-verifier")`。验收人从现有名册选一名非作者。这个调用只写在带 `spawn_teammate` 的 `leader_workflow_autonomous` 与 `leader_workflow_hybrid_autonomous`，并优先于派单里的另选非作者。预定义工作流不写这个调用。验收人不计入执行者人数。处于思辨阶段时不使用任务看板（禁止 `view_task` / `create_task`）。

`TeamContextTracker` 不再把用户原话正文写入历史。自主模式 `_deliver_review_request` 调用 `review_delivery.build_review_request_body`，按成员名分两档。去重键是 `(task_id, review_round, member_name)`。调度模式把 `TASK_SUBMITTED_FOR_REVIEW` 改挂 `on_task_board_event`，不走这段正文。

`jiuwenswarm` 的 Accel 成本段和 `build_swarm_sop_hint` 已去掉「先定 topology / 先挂 recipe」。Swarm Skill 的验收人用 skill 里的验收角色。`verify_task` 与 `contract_verifier.md` 正文未改。

`build_user_request_baseline_text` 仍留在 `prompts/messages.py`，送审正文不调用它，由 `review_delivery.py` 自己读文件并截断。8000 字上限是 `USER_REQUEST_INLINE_CHARS`，两处共用。

任务卡含【验收规格路径】时，送审消息在两档验收人里都列出这些路径，并在发出时读一次。读不到或内容为空，消息写明 `verify_task(decision='fail')`，类别规格不可用。路径有正文时只要求 `read_file`，不把规格全文贴进消息。没有该小节则不写这一段。`verify_task` 仍由验收人调用。用户后续原话继续追加为 Follow-up；落盘前只去掉协作说明。运行时在 Leader 回合前落盘。Leader 的系统提示、任务工具说明和团队说明都不写这个文件名。其他成员的团队说明在文件第一次出现时带上路径，并写明不要为核对原话去读；Follow-up 不再为它重发团队说明。正文由送审消息带给验收人。

## 第一刀：去掉 topology，提示词换地方

本刀的文件清单和必须保留的句子以下面的表为准。送审正文见 D3、D4，已在同一次改动里落地。

### 保留

从 `build_team.md` 的 Q1–Q3 和建队后动作里留下这些判断，只改它们的落点，不删条件：

- Leader 不计入编制，禁止亲自实现、改交付文件或代替验收。禁止自己干活冒充「少派一个人」。
- 单执行者：单主线、共享状态、同一仓库或主文件上的顺序实现、流水线强依赖（A 出才做 B）、roles 或步骤多但产物仍是一条交付线。
- 多执行者：可并行且彼此独立的多主产物，或领域差到一个人盖不住。示例保留：3 个以上竞品各出摘要、多个互不依赖的库或包各自构建或 fuzz、多份独立 CSV 或报告并行后再汇总。拿不准时先一名执行者，不要直接铺开。后面仍可再 `spawn_teammate`。删掉「恰好 N 人」「禁止再拉人凑人数」。
- 验收人只绑在产生用户所要文件的那条任务上。规格指 skill、手册、附件或任务卡里的可检查标准，用户原话不算规格。不产生要留下的文件且没有会改变单位、归因、形状、路径或禁项的第二种读法时，可以不配。角色链包括最后一环照常执行。Leader 自己写「已验收通过」不算验收。
- 默认团队和混合团队都可以从零拉起 `contract-verifier`。预定义团队不能 spawn，验收人从已有名册选。验收人不计入执行者人数。
- `leader_policy.md` 里「验收标准保持稳定」「任务内容对齐用户原话」保留。`dispatch_autonomous_leader.md` 里思辨协议（参与范围、接棒必达、Leader 不做中转、收束）原句不动。Accel 里「压成本 ≠ Leader 自己动手」、交付路径硬规则、最小交付原句不动。

### 代码

| 文件 | 改什么 |
|---|---|
| `tools/tool_member.py` | `SpawnTeammateTool.invoke`：`member_name` 为 `contract-verifier` 时，用 `contract_verifier_prompt(language)` 覆盖传入的 `prompt`。其他名字不动。 |
| `tools/tool_factory.py` | 只给 `SpawnTeammateTool` 传入团队 `language`，让人设语言和团队一致。`BuildTeamTool` 不加这个参数。 |
| `prompts/verifier_recipe.py` | 运行路径用 `is_contract_verifier`、`contract_verifier_prompt`、`contract_verifier_template_path`。`build_verifier_spawn_recipe` 不再由 `build_team` 返回。 |
| 不改 | `tools/team.py`、`tools/models.py`、`tools/database/engine.py`、`team_dao.py`、`build_team.md`、`spawn_teammate*.md`、`reviewer.md`、`reviewer_verifier.md`。基线没有 topology 列，这次也不加。 |

### 提示词

| 文件 | 改什么 |
|---|---|
| `prompts/{cn,en}/leader_policy.md` | 保留「验收标准保持稳定」，并写「任务内容对齐用户原话」。组建成员和「没有合适的人就造一个」只在当前工具集包含 `spawn_teammate` 时成立；没有该工具时只用已有名册。 |
| `prompts/{cn,en}/leader_workflow_autonomous.md` | 第 3 步是执行者编制：只决定拉几名执行者，验收人不计入该人数。名册没有不承担该任务的验收角色时，在这里拉起 `contract-verifier`，不传 `prompt`。 |
| `prompts/{cn,en}/leader_workflow_hybrid_autonomous.md` | 同一套编排。需要验收人而名册没有合适人选时，在这里从零拉起 `contract-verifier`，并优先于派单里的另选非作者。 |
| `prompts/{cn,en}/leader_workflow_predefined_autonomous.md` | 不写拉起验收人的调用。思辨阶段不使用任务看板；用户要求先讨论再交付时，讨论结束后进入任务步骤。验收人只从现有名册选一名非作者。 |
| `prompts/{cn,en}/dispatch_autonomous_leader.md` | 有规格仍指定验收人。角色链包括最后一环照常执行；验收人从现有名册选一名非作者，且不是 assignee。本文件不写拉起 `contract-verifier` 的调用。长时间无人认领时，没有 `spawn_teammate` 就只在名册里等待或改派。处于思辨阶段时禁止 `view_task` / `create_task`，启动讨论仍须 `debate_invite=true`。 |
| `prompts/{cn,en}/dispatch_scheduled_leader.md` | 只删「填写 topology」这句。调度临时验收流程不改。 |
| `jiuwenswarm/.../accel/prompts.py` | 成本段不写拉起 `contract-verifier` 的调用。验收人从现有名册选一名非作者。Swarm 条件句只保留：执行者来自 roles/，最后一环照常执行，优先用不承担该任务的验收角色。 |

英文文件与中文同一结构，条件句逐条对照，不另写一套标准。

## 现网入口

| 行为 | 现位置 | 这次怎么动 |
|---|---|---|
| `build_team` 把条文放进工具结果 | `tools/tool_team.py` | 不再返回 `verifier_spawn_recipe`，也不返回条文 |
| 条文从模板读出 | `prompts/verifier_recipe.py` 的 `build_verifier_spawn_recipe`；模板在 `prompts/{cn,en}/contract_verifier.md` | 模板文件不改内容。另给送审逻辑一个「模板绝对路径」 |
| 组长传入的 prompt 写入成员行 | `tools/tool_member.py` `SpawnTeammateTool.invoke` 约 182–187 行，`prompt=inputs.get("prompt")` | 名字是 `contract-verifier` 时改为模板正文 |
| 用户原话写入该成员历史 | `team_context.py` 约 144–146 行，`_inject_user_request = is_contract_verifier(...)` | 关掉。用户原话只在送审时读 |
| 用户原话正文与 8000 字上限 | `prompts/messages.py` `build_user_request_baseline_text`，`_USER_REQUEST_INLINE_CHARS = 8000` | 送审复用同一上限。缺文件时正文标明没有用户原话 |
| 用户原话路径 | `user_request.py` `user_request_path(workspace)` → `<workspace>/USER_REQUEST.md` | 送审消息里写这个绝对路径 |
| 送审消息 | `task_board.py` `_deliver_review_request`：i18n 一句 + `render_event(kind="task-review-request", task_id=...)` | 保留这句和这个 `kind`，在 body 后追加本轮材料 |
| 落票 | `TeamTaskManager.verify_task` | 不改 |

调度送审走 `scheduler.py` 与 `render.meta_review_request`，不经过 `_deliver_review_request`。那些文件不改。

## 送审消息正文

`render_event` 的属性保持 `kind="task-review-request"` 和 `task_id`。轮次写在正文里。开头仍是现有 i18n：

```text
[待验证] 任务 [{task_id}] 已由 {author} 提交验证，你是该任务的验证者。请通过 view_task(action=get) 查看产出，然后用 verify_task(decision='pass'|'fail') 给出验证结论。
```

其后追加一块。两种验收人块不同。

### 默认席

```text
【本轮验收｜仅 task_id=<id>｜review_round=<n>】
可机测条件……

## 验收规格路径（本轮送审时读取）
- `<路径>`：内容为空 / 读不到 / 有正文，验收前用 read_file 精读
上列路径有的读不到或内容为空时，写明 verify_task(decision='fail')，类别规格不可用。没有该小节则整段省略。

验收条文已在你的系统人设中，本消息不重复。

USER_REQUEST 路径：`<workspace>/USER_REQUEST.md`

## 用户原话（本轮送审时读取）
<文件正文；超过 8000 字则截断并写「已截断，请按上面的路径 read_file」>
```

文件不存在、读失败或正文为空时，路径仍写出，用户原话一节写「本轮没有读到 USER_REQUEST.md」。

### skill 验收角色与预置成员

```text
【本轮验收｜仅 task_id=<id>｜review_round=<n>】
下面的验收条文只用于对本 task_id 调用 verify_task。它不替换你的角色人设。条文里的「不实现、不改交付文件」只约束你对本 task_id 的这一次验收，不约束你在其他任务上的本职工作。

USER_REQUEST 路径：`<workspace>/USER_REQUEST.md`

## 验收条文
<temp_verifier.md 全文；超过 8000 字则从末尾截断，并补上该文件路径与「已截断，请按契约路径 read_file」>

## 用户原话（本轮送审时读取）
<同上，8000 字上限>
```

非默认席贴的是 `prompts/<cn|en>/temp_verifier.md`，不从 `contract_verifier.md` 删句。常驻席 spawn 仍使用带身份句的 `contract_verifier.md`，送审消息不重复这份人设。两份兼职模板都低于 8000 字，未截断时不写契约路径。超过上限才写出 `temp_verifier.md` 的路径，供 `read_file` 续读。用户原话路径整段输出，不套用正文字数上限。

冷恢复 `_replay_pending_reviews` 会再次调用 `_deliver_review_request`。那一次按当时磁盘上的 `USER_REQUEST.md` 重读。进程内去重键改为 `(task_id, review_round, member_name)`，避免同一轮把两名验收人收成一次。每个成员进程本来就有自己的 handler；加上成员名是为了和「按人发不同正文」一致。

## 开发单元

按这个顺序改。前一项的测试通过后再做下一项。

### D1. `build_team` 不再返回条文

文件：`prompts/verifier_recipe.py`、`tools/tool_team.py`。

- `build_team` 不返回 `verifier_spawn_recipe`。`build_verifier_spawn_recipe()` 只保留成员名、展示名和简介，供单测核对身份字段，运行路径不调用。
- 不必传 `prompt` 写在 `spawn_teammate` 工具说明，不写在 `build_team` 的 `map_result`。
- `test_verifier_recipe_fields` 断言配方无 `prompt`，并直接断言 `load_template("contract_verifier")` 仍含「交付路径硬规则」等原句。`test_build_team_topology_and_recipe` 断言 data 与 `map_result` 都没有 `verifier_spawn_recipe`。

完成标准：`team_mode=default` 的 `build_team` 成功，返回里没有 `verifier_spawn_recipe`，也没有模板正文。

### D2. 默认席人设在 `spawn_teammate` 写入

文件：`tools/tool_member.py`。

在 `SpawnTeammateTool.invoke` 调用 `spawn_member` 之前：

- `is_contract_verifier(member_name)` 为真时，`prompt` 改为 `load_template("contract_verifier", language).content.strip()`。调用者传入的 `prompt` 不使用。
- 其他 `member_name` 仍用 `inputs.get("prompt")`。

`SpawnTeammateTool` 今天没有语言参数。语言取团队规格里的 `language`（与 `handlers/message.py` 的 `_language` 相同来源）；规格没有时用 `cn`，与 `load_template` 的默认一致。不要为了语言去改调度代码。

完成标准：`spawn_teammate(member_name="contract-verifier")` 即使传入另一段 prompt，成员行 `prompt` 等于对应语言的 `contract_verifier.md`。`spawn_teammate(member_name="check-weights", prompt="领域角色稿")` 的成员行仍是「领域角色稿」。

### D3. 关掉按名字写入历史的用户原话

文件：`team_context.py`。

删除 `_inject_user_request = is_contract_verifier(member_name)` 及其后只为这一条服务的发送。`pending_text` 不再包含 `build_user_request_baseline_text` 的验收基准块。

`build_user_request_baseline_text` 保留，送审正文不调用它。文件缺失时它仍返回 `None`。

完成标准：`test_tracker_injects_user_request_for_contract_verifier` 改为：成员名是 `contract-verifier` 时，`pending_text` 不含 `USER_REQUEST.md` 正文。身份、花名册等其他块保持原样。

### D4. 送审消息按上表拼接

文件：新建 `openjiuwen/agent_teams/review_delivery.py`（或放在 `prompts/messages.py`，优先独立模块，避免 `messages.py` 再膨胀）。调用点只在 `agent/coordination/handlers/task_board.py` 的 `_deliver_review_request`。

函数输入：`member_name`、`task_id`、`author`、`review_round`、`workspace_path`、`language`。输出一整段 body 字符串。

- 第一段永远是 `t("dispatcher.task_submitted_for_review_to_reviewer", ...)`。
- `is_contract_verifier(member_name)` 走默认席模板；否则走 skill / 预置模板。
- 用户原话在本函数内读取 `user_request_path(workspace_path)`，不读历史，不写库。
- 截断：用户原话和条文各自最多 8000 字（与 `_USER_REQUEST_INLINE_CHARS` 相同常量，提到 `review_delivery.py` 或从 `messages.py` 导出，避免两个魔法数）。截断时保留开头，末尾加一行说明和对应路径。
- `_deliver_review_request` 用 `self._blueprint.member_name` 作为当前验收人。工作区路径用该成员已有的 team workspace。语言用团队规格，缺省 `cn`。
- 去重键改为 `(task_id, review_round, member_name)`。

不改 `verify_task`。不写新表。不改 `render_event` 的参数列表。

完成标准见下表 V-04 至 V-08。

### D5. 编制和验收从 `topology` 拆开

`topology` 今天做两件绑在一起的事：

- 编制：`Team._topology_spawn_rejected` 用 `topology_llm_cap`。`solo` 最多 1 名 LLM 队友，`reviewed` 最多 2 名，管整次团队，后面再加人会被拒绝。
- 验收：`topology_needs_verifier` 只在 `reviewed` / `multi` 时把默认席放进 `build_team` 的返回。工具说明把 `solo` 写成不挂 reviewer，把 `reviewed` 写成主交付必须挂 `contract-verifier`。省略入参时 `normalize_topology` 还会落成 `reviewed`。

`build_team` 对同一个 `team_name` 只成功一次。`TeamDao.create_team` 再次插入同一团队名时触发主键冲突，返回失败，`Team.build_team` 随之抛出 `Failed to create team`。`clean_team` 删掉团队行之后可以再建，那是新的一次建队，不是同一支活团队改模式。

同一支团队后面可以先讨论、再认领任务，也可以换一种用户问题。这些选择发生在 `send_message`、`spawn_teammate`、`create_task` 上，每次调用都能看见。写在 `build_team` 上的编制值会跟着团队行活过后面所有问题，所以这次不加 `staffing`，也不再写入新的 `topology`。

验收已经由 `reviewer` 和 D1–D4 负责。`reviewed` 不再作为编制档。人数闸也去掉，避免建队时的旧值挡住后面加人。

当前落地：

- 基线 `dev-stable` 没有 `topology` 列。这次不改 `team.py`、`models.py`、`engine.py`、`team_dao.py`，也不改 `build_team.md`。
- `build_team` 不返回 `verifier_spawn_recipe`。调用里如果还带着 `topology`，工具忽略多余字段，不报错。
- 默认团队和混合团队都可以从零 `spawn_teammate(member_name="contract-verifier", display_name="验收员")`，不必传 `prompt`。展示名缺省时用 `member_name`。预定义团队不能 spawn。
- 处于思辨阶段时禁止 `view_task` / `create_task`。用户要求讨论之后再交付时，讨论结束后再使用任务看板。
- 交付编制只数执行者。验收人不计入这个人数。从名册选验收人写在 `dispatch_autonomous_leader.md`。拉起 `contract-verifier` 的调用只写在带 `spawn_teammate` 的自主与混合工作流，不写回 `build_team.md`，也不写进预定义工作流。
- `dispatch_scheduled_leader.md` 里若仍要求填写 `topology`，删掉该参数要求。不改调度模式的临时验收流程。

运行路径不再调用 `topology_llm_cap`、`topology_needs_verifier`，也不再把空值收成 `reviewed`。`schema/topology.py` 若已无引用，随测试删除。

### 从零组队的 bench 怎么选

Bench 多数是 `team_mode=default`，名册从零开始，而且用户问题在组长调用 `build_team` 之前就已经在本轮上下文里。建队仍然只建空壳。编制和验收用本轮后面的工具调用表达，不写进 `build_team` 的参数。

组长工作流现在的第 3 步就是这个入口：`prompts/cn/leader_workflow_autonomous.md` 写的是「确保本轮所需成员已经就位」。新建团队时按本轮问题 `spawn_teammate`；团队已在时先看名册，只补缺口。第 10 步允许后面再补人。单主线、并行和验收都写在这份 Leader 流程里，不写在 `build_team.md`。

同一轮里的顺序：

1. `build_team`：注册 Leader。返回里没有默认席名片，没有长文，没有编制档。
2. 看当前这条用户问题：
   - 只要观点、判断、取舍：`spawn_teammate` 拉讨论所需的人，再用 `send_message`。先不建任务。
   - 用户明确要先讨论再交付：先 `send_message`，讨论结束后再走下面的交付步骤。
   - 单主线或共享状态的交付：spawn 一名执行者。
   - 可并行且彼此独立的多份产物：按能力缺口 spawn 多名执行者。
3. 这条问题需要可检查的交付物时，再决定验收。默认团队或混合团队，名册里还没有合适验收人：`spawn_teammate(member_name="contract-verifier", display_name="验收员")`，不必传 `prompt`。展示名缺省时用 `member_name`。预定义团队从已有名册选。然后在主交付任务的 `reviewer` 里写上这个名字。纯讨论不写 `reviewer`。验收人不计入执行者人数。
4. 下一问到来时不调用 `build_team`。沿用已有成员；不够再 spawn。这一问的主交付单独决定要不要 `reviewer`。

回放 bench 时看这三处，不看 `build_team` 的参数：本轮 `spawn_teammate` 的 `member_name` 列表、有没有 `create_task`、主交付的 `reviewer` 是否非空。

`jiuwenswarm` 的 `agents/harness/team/accel/prompts.py` 里原先要求 `build_team(topology=...)` 的句子，已改成以 Leader 流程中的编排规范和验收指导为准。调度临时验收流程没有改。

完成标准见 V-12、V-13。

## 验收

| 编号 | 入口 | 预期 |
|---|---|---|
| F90-V-01 | `build_team` | 返回无 `verifier_spawn_recipe`；schema 无编制参数；不新增 `topology` 列 |
| F90-V-12 | 同一 `team_name` 第二次 `build_team`，以及 `leader_workflow_autonomous.md` | 第二次失败；第三个人不被人数闸拒绝；`build_team.md` 不再出现单主线 / 并行 / `contract-verifier`；这些句子在 Leader 流程第 3 步 |
| F90-V-13 | 同一团队再 spawn 第三名成员 | 不因人数闸拒绝 |
| F90-V-02 | `spawn_teammate(member_name=contract-verifier)`，传入别的 prompt | 成员行 prompt 等于 `contract_verifier.md` |
| F90-V-03 | `spawn_teammate` 其他名字 | prompt 等于调用者传入的字符串 |
| F90-V-04 | 名为 `contract-verifier` 的成员第一次 `pending_text` | 不含用户原话正文 |
| F90-V-05 | 该默认席收到 `TASK_SUBMITTED_FOR_REVIEW` | `<team-event kind="task-review-request">` 含原「待验证」句、本 `task_id`、`USER_REQUEST` 绝对路径和当时文件正文；不含第二份「交付路径硬规则」 |
| F90-V-06 | 其他验收人收到同一事件 | 含「仅 task_id=…」、契约绝对路径、条文全文、用户原话路径和正文；该成员自己的 prompt 不变 |
| F90-V-07 | `USER_REQUEST.md` 长于 8000 字，或模板被测例撑过 8000 字 | 正文截断并写明；两条路径仍完整 |
| F90-V-08 | 文件缺失 | 消息仍发出，用户原话一节写明本轮没有读到 |
| F90-V-09 | `_replay_pending_reviews` | 按调用时的文件重读后再送 |
| F90-V-10 | `reviewer` 为空就完成 | 不调用 `_deliver_review_request` |
| F90-V-11 | `dispatch_mode=scheduled` | 仍走 `meta_review_request`，上述 body 不出现 |

现有用例 `test_verifier_recipe_fields`、`test_build_team_topology_and_recipe`、`test_tracker_injects_user_request_for_contract_verifier` 按 V-01、V-04、V-12 改断言。`test_hybrid_ignores_topology_and_recipe` 仍要求预置模式的 `build_team` 不带 `verifier_spawn_recipe`。人数闸用例改为 V-12、V-13 的预期。调度测试的预期不改。

## 明确不改

- `agent/scheduling/**`、`message_template.py`、`prompts/**/reviewer.md`、`scheduler_review_request.md`。
- `TeamTaskManager.verify_task` 与 `team_review_vote_*`。
- `prompts/{cn,en}/contract_verifier.md` 的句子。常驻席人设不改。兼职送审用 `temp_verifier.md`，范围声明仍写在送审消息头上。
- SwarmFlow `workflow/review.py`。
- 调度模式的临时验收正文。Accel 与 `swarm_skill_session.py` 只去掉过时的 `topology` / recipe 指示，不把 `contract_verifier.md` 放进 Accel。

## 风险

- 条文开头是「不实现、不改交付文件」。skill 验收人若还要写自己的产物，只能靠消息头的「仅限当前 task_id」把这句话圈在本轮验收里。头必须出现在条文之前，截断从条文末尾砍，避免把头砍掉。
- `build_team` 不再展示默认席名字后，组长可能少 spawn。成员名和「不必传 prompt」写在 `spawn_teammate` 工具说明和 Leader 验收指导里。名单仍由组长填写；名单为空的任务直接完成。
- 去掉人数闸之后，`default` 模式可以无上限加人。这是把编制交给组长按轮次决定。预置模式本来就没有这个闸。
- 送审文字会留在兼岗的对话历史里。下一轮实现任务仍能看见上一轮条文。头里的 task_id 是唯一范围，没有表去作废旧消息。
- 验收人可以不读这条消息就调用 `verify_task`。与今天相同。
