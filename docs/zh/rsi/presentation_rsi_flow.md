# PPT RSI 有状态优化流程

`run_rounds` 管理 Brief 对齐、确认、生成、检查、修改及修改后的复检。
它是异步 Python 接口，工作目录标识一个任务；同一目录同时只允许一个执行者。

```python
from openjiuwen.rsi.artifact_rsi.ppt_opt import FlowConfig, confirm_brief, revise_brief
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import run_rounds

result = await run_rounds(
    "制作技术汇报 PPT", workspace=workspace, model=model,
    rounds=5, model_name=evaluator_model,
    config=FlowConfig(max_runtime_seconds=43200),
)
```

首次得到完整候选 Brief 后返回 `WAIT_USER`，调用方展示 `result.brief`。
`brief_revision` 标识该版本，`brief_deadline` 是 UTC Unix 时间戳。
模型输出的兼容字段 `status="confirmed"` 不等于用户确认。

- 用户确认：调用 `confirm_brief(workspace, result.brief_revision)`，然后再次调用 `run_rounds`。
- 用户修改：调用 `revise_brief(workspace, result.brief_revision, feedback)`，再次运行生成候选 Brief；revision 增加，重新等待 180 秒。
- 截止时间到达：调用方的定时器或作业队列再次调用 `run_rounds`，系统记录 `source="timeout"` 并默认确认当前版本。库自身不启动后台定时器。
- 缺少关键输入：返回 `wait_reason="clarification"`，无截止时间，不能超时确认。使用 `revise_brief` 提交补充后继续。
- 确认后不接受内容反馈；旧 revision 的操作会失败。`cancel_task(workspace)` 可请求终止，最迟在下一个预算检查点停止新工作。

## 状态与停止

主路径为 `INIT → BRIEF_ALIGN → WAIT_USER → GENERATE → RENDER → EVALUATE → DECIDE`。
需要修改时经过 `PLAN → EXECUTE → RENDER → EVALUATE`，每次修改均复检。
状态机在评估后决定结束任务或进入 `PLAN`，再根据计划是否包含可执行修改决定是否进入 `EXECUTE`。
`rounds` 是最大修改次数，不包含初稿评估和最后一次修改后的评估。

- `COMPLETED`：覆盖完整、硬约束通过、无关键阻断或回归，且满足质量目标。
- `CONVERGED`：连续两次修改没有有效改善，尚不能宣称交付合格。
- `STOPPED`：轮次或预算耗尽、用户终止、失败或没有可执行的修改。
- `RECOVERY`：暂时性连接、超时或 I/O 错误进行有限重试，默认最多补试一次。

默认质量目标 85；仅当评估提供真实分数时使用单轮至少 1 分的提升阈值。
现有检查器的分数由通过状态映射，不用于计算收益；此时用未解决问题集合是否严格缩减判断改善。
最佳版本优先考虑评估完整、硬约束和回归，再考虑达标和质量；表现相同保留较早版本。
`result.artifact` 为推荐产物，可能与 `task.current_artifact` 不同。无完整评估版本时返回当前产物，
`artifact_reviewed=False`；`artifact_qualified` 明确表示推荐产物是否满足当前检查的交付条件。
即使有报告，也应同时检查任务状态，不能把停止或收敛当成达标。

## 预算与恢复

### 集中提问与最终字段确认

新任务设置 `FlowConfig(brief_questionnaire_enabled=True)` 可启用两步确认：

1. Agent 一次解析请求并返回全部待澄清问题，每题严格三个单选项，结果保存在任务
   `brief_questions`，候选数据保存在 `brief_draft`。返回 `WAIT_USER/brief_questions`，
   调用方只展示问题和选项，不展示候选 Brief。
2. 调用 `brief.answer_questions(workspace, revision, answers)`；answers 是问题 ID 到
   选项 ID 的映射。函数校验版本及选项，以已保存的选项更新候选，写入 Brief 修订文件，
   返回 `WAIT_USER/brief_confirmation`，不调用生成器。
3. 调用方展示可编辑 Brief，并在最终用户确认后继续 `run_rounds`。此模式不会因
   Brief 超时自动确认。JiuwenSwarm 工作台另提供保存用户编辑后继续的宿主接口。

此开关默认关闭，旧任务与旧调用方保持原流程。问题类型 `BriefQuestionnaire` 和
`collect_questions`、`answer_questions` 由 `openjiuwen.rsi.artifact_rsi.ppt_opt.brief` 导出。


统一累计 Brief、生成、修改、内容、指令和视觉检查的模型输入/输出 token，重试也计费。
任务累计 token 不设上限，仅统计消耗；默认有效执行时间为 43,200 秒（12 小时），等待用户期间暂停计时。
在调用前检查执行时间和终止请求，调用后累计真实 usage；单次模型调用的输出限制仍保留。
usage 缺失或中断后存在未完成记账时标记统计不完整，已知消耗继续累计，不因此停止任务。
兼容字段 `max_tokens` 以及旧任务保存的累计 token 限额均不再生效，预算摘要中该值为 `null`。
执行时间耗尽时不额外运行最终验收，最后产物可能尚未检查。

注入自定义阶段回调时，回调内模型调用必须使用 `budget_model` 或 `current_budget` 记账；
外部 MCP 服务、Skill 启动的独立程序若自行调用模型，其供应商费用不在本地模型 usage 的可观测范围内。

`task.json` 保存配置、状态历史、确认凭据、预算摘要、版本和评估索引；
`briefs/revision-N.json` 保存各版 Brief，`budget/calls/` 保存调用消耗。
默认评估器在每版已确认的 Brief 首次评分时生成 `briefs/revision-N.probes.json`。
每个维度按重要性保留最多 3 条动态探针，四个维度合计最多 12 条。
恢复旧版六维探针文件时，只执行四个保留维度，沿用原探针 ID。
该版 Brief 的后续轮次、候选版、回滚复评和任务恢复共用这份动态探针定义。
`rounds/N/` 保存正式 `evaluation_report.json` 和需要修改时的 `edit_plan.json`；原始 `review/report.json` 和 `visual_report.json` 保存在对应的候选评估目录。
合并后的 `evaluation_report.json` 使用同一个 `issues` 列表保存内容、指令、视觉和评分发现的问题。

再次调用同一目录时复用已提交结果，不重新生成整份 PPT。
Swarm 通过 `run_rounds(..., recover_interrupted=True)` 启用可恢复中断。恢复前先读取任务状态和产物索引。已完成的大纲和内容有按 Brief 版本保存的断点，已完成的评估可复用对应的版本报告。生成和修改先在独立尝试目录写文件，完成后再发布，并以产物索引中的成功记录推进阶段。若进程中断在文件发布和状态更新之间，恢复时补完同一份发布记录。缺少成功记录时，从已保存的输入重做当前阶段。该选项关闭时，结果不明的生成或修改仍按独立调用的原有规则停止。

正常取消保留工作区和已结算的活动耗时。进程被强制关闭时，恢复使用最近一次已落盘的运行时间，关机间隔不计入预算。同步评估线程尚未退出时，仍持有工作区锁，避免恢复任务与旧线程同时写入。
旧任务保留历史文件并进入 Brief 确认，新评估写入后续轮次；不会补造旧用户确认记录。
已终止任务只返回持久化结果；如需重新尝试或更换配置，使用新任务目录。

默认生成和修改只让 Agent 编写 `artifacts/ppt-vN/pages/page-N.pptx.html` 对应的逐页源文件及本地资源。
仓库适配器用 Chromium 和开源 `html-to-pptx` 导出同版本的 PPTX。首次使用前运行 `uv run playwright install chromium`。

通过 AgentServer 提交 `artifact_type="presentation"` 任务时，由 jiuwenswarm 的 `provider_factory.py` 注册 `PresentationArtifactProvider`。
同目录的 `artifact_adapter.py` 组装 `ArtifactEngineRequest`，`presentation_provider.py` 将 `template_path` 和 `materials_path` 映射为 `run_rounds` 的 `templates` 和 `materials`，将 `max_runtime_seconds` 映射为 `FlowConfig.max_runtime_seconds`。
这三个文件位于 `jiuwenswarm/agents/harness/common/rsi/`。参见 [配套集成 PR 11490](https://gitcode.com/openJiuwen/jiuwenswarm/merge_requests/11490)。

本机 PPT 技能可为设计和单页修改提供排版指导。新任务可传入以下配置，`directories` 按优先级填写，流程挂载第一个包含匹配技能的目录。

```python
from openjiuwen.rsi.artifact_rsi.ppt_opt import FlowConfig, PptSkillConfig

config = FlowConfig(ppt_skills=PptSkillConfig(directories=("/path/to/local/skills",)))
```

自动发现要求技能的 `SKILL.md` 在 YAML 元数据中声明 `metadata: {ppt-rsi: html-slide}`，并提供 `name` 和 `description`。
配置 `enabled_skills=("my-slide-editor",)` 可按子目录名显式启用已有技能，包括未声明能力标记的技能。
配置目录中没有匹配时，流程再查找宿主的 `~/.jiuwenswarm/service_default/agent_default/agent/jiuwenclaw_workspace/skills`。
两处都没有匹配时，流程按内置 HTML 规范继续生成和修改。

HTML 页面使用静态 CSS，不使用外链资源或脚本。文本可在 PowerPoint 中编辑，部分图形会以图片导出。
默认修改要求每个目标页都写回 HTML，且 Chromium 渲染画面与上一版有可见差异；任一页不满足时不导出或登记新版本。
需要沿用原生 PPTX 模板或母版时，默认 HTML 生成链路会报告不支持；单独编辑已有 PPTX 仍走原来的入口。

默认评估渲染候选版本生成的 HTML，固定探针、动态探针评分和 13 项确定性空间规则共用页面快照。
固定探针和动态探针评分共用页面文字、表格、图表等证据，以及 query、Brief 和用户确认的大纲及逐页内容。确认稿快照保存在评估输入的
`source_pack/approved_content.json`，其中原始需求和已确认的 Brief 与确认稿分别记录。事实核验使用来源证据。
固定探针逐条检查候选问题是否与适用于该页或元素的明确用户要求冲突。只有遵守该要求必然触发的发现才跳过，
同页其他缺陷照常判定。该规则用于生成新问题。需求或确认内容变化后重新评估。
整套检查允许内容换页，单页检查读取对应页的确认稿。同一确认稿在各轮共用，确认稿变更时重新评估固定探针。
如果候选版本没有任何生成的 HTML 页，内容检查使用从 PPTX 文字重建的页面兜底，固定 B01、B07、B09、B10标记为未完成。
空间报告仍记录真实页面证据缺失。`visual_coverage_complete` 表示页面采集和空间规则均已完成。
动态单页探针按页取证，整套探针读取整套的结构化证据。视觉探针附对应截图，内容探针按需附有图片或图表的页面截图。
缺少页面、渲染失败或评分探针未能给出有效结论时，标记评估覆盖不完整。视觉评估检查 HTML 的渲染结果，不检查 Office 的实际显示效果。

默认评分器基于原始需求、已确认的 Brief 生成全面性、洞察深度、指令遵循和可读性四个维度的动态探针，同时使用 16 条固定探针：
A01、A02、A03、A04、A06 检查叙事；B01 比较整套页面的视觉一致性；B07 检查图形形式与信息关系是否匹配，B09 检查空间分配，B10 检查数据可视化，三者逐页评估、各计一票；
C01、C02、C05 检查内容完整性；D02、D04、D05、D06 检查数值、图表解读、因果与比较、语言质量。
按布局、一致性、文字排版和视觉表达查找已有检查及其执行状态，见[视觉探针四维索引](presentation_visual_probes.md)。
报告的 `overall` 包含全面性、洞察深度、指令遵循、可读性，以及 `fixed_probes`。
默认流程通过 `instruction_following` 动态探针评估指令遵循。
每项按组内通过率换算为 0–10 分。顶层 `total_score` 使用全部动态和固定探针的通过率，换算为 0–100 分。
动态探针每次请求只评一条。单页探针按页调用，跨页或整套探针一次读取整套文稿。
每条探针等权。汇总时，只要有一个子判定失败，整条探针就算失败；其余情况均判通过，包括全部未完成和没有子判定。
`ppt_bench` 记录探针文件路径、哈希、通过数、总数，以及逐条判定、理由和相关页码。
分组分数和总分按汇总状态计算；逐页明细保留原始判定。存在未完成的子判定或空明细时，评估覆盖仍记为不完整。
动态探针集无法生成或加载时，总分为 `null`。
`ready_for_delivery` 表示是否满足交付条件。

默认评估先复核上一已接受版本的未关闭问题，再检查新问题。累计清单写入工作区 `issue_list.json`，
并在 `rounds/N/issue_list.json` 保存本轮快照供 Edit Plan Agent 使用。已确认修复的条目标为 `resolved`，无法确认修复的仍为 `open`，复发沿用原 ID。
动态探针与固定探针的重复发现由模型按缺陷分组，程序验证分组后合并问题，并保留来源探针和证据。
去重按完全相同的影响页集合分批，每批模型输出上限为 8,192 token。单批失败时保留该批原始问题，
成功批次照常合并。只要有批次失败，报告的去重状态记为 `failed`，错误字段记录失败页集合和原因。
问题合并后的条数与探针计分独立。
布局和视觉按页复用，内容按检查项、输入和页范围复用；未完成的检查不会作为明确结论复用。
候选版及其报告保存在 `rounds/N/trials/`；只有通过回归验收的版本才更新正式清单。
可定位到目标页的回归先尝试逐页恢复并重新验收，其他情况保留此前已接受的版本。

## 流程日志

PPT RSI 默认将流程日志写到 `workspace/logs/pipeline.log`，不新增 Agent 调用轨迹，也不重定向 SDK 原始日志。
日志按行保存 JSON，时间为 UTC+8；每个记录包含 `metadata.event` 事件名、中文说明，以及适用的
task_id、invocation_id、iteration、stage、artifact_id 和 evaluation_id。

默认配置如下，旧任务缺少配置时自动采用这些默认值：

```python
from openjiuwen.rsi.artifact_rsi.ppt_opt import FlowConfig, PptLoggingConfig

config = FlowConfig(logging=PptLoggingConfig(
    enabled=True, level="INFO", console=False,
    max_field_chars=4000, max_bytes=10 * 1024 * 1024, backup_count=10,
))
```

`console=True` 同时打印流程日志到后端终端；`enabled=False` 禁用本模块的流程日志。
这些开关不改变 Paper RSI、SDK 或根 logger 的输出配置。配置随任务保存，恢复任务会追加原日志。
轮转文件为 `pipeline.log.1` 至 `pipeline.log.10`。

关键事件包括 `run_rounds.start/return`、`task.created/resume/end`、`state.transition`、
`brief.align.start`、`brief.completed`、`brief.confirmation_required`、`brief.confirmed`、
生成/评估/修改阶段的开始与结束、`stage.retry`、`evaluation.result`、`plan.created` 和停止原因。
等待确认只表示后端已生成确认请求并返回，不能据此判定前端已经展示或用户已经收到消息。
返回 `WAIT_USER` 会记录调用返回，但不会记录整个任务结束。

每次检查记录 `issue_list` 总数和逐条 `issue.item`，包含质量或指令问题的 ID、严重程度、页码、描述、
建议及完整报告位置。空清单明确记录零个问题；覆盖不完整单独标记。
长字段截断后记录 `truncated=true`，但不会省略后续问题条目。
日志递归脱敏密钥与敏感字段，不记录完整 HTML、图片、模型提示词或附件正文。

独立调用 `review_run` 或 `check_step` 时，默认写到 `<output_dir>.logs/pipeline.log`，使用同级目录以保持输出目录必须不存在的约束。
也可以显式汇入某个任务的日志目录：

```python
from openjiuwen.rsi.artifact_rsi.ppt_opt import check_step, logging_scope

with logging_scope(workspace, task_id="my-task", config=PptLoggingConfig(console=True)):
    step = check_step(request)
```

检查记录 `<接口名>.start/result/end` 和异常时的 `<接口名>.error`；输入校验失败也有日志。
独立调用若未提供可解析的输出目录，需要用 `logging_scope` 指定日志位置，不会向当前目录随意写入日志。
`run_rounds` 当前不调用 `check_step`，只有实际调用该接口才会记录相应事件。
异步任务和 `asyncio.to_thread` 继承日志上下文，手动创建线程时应使用 `contextvars.copy_context` 传递，
或在线程内显式打开 `logging_scope`。日志写入失败只向标准错误输出一次固定提示，不影响任务结果或原异常。
