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

统一累计 Brief、生成、修改、内容及指令检查的模型输入/输出 token，重试也计费。
任务累计 token 不设上限，仅统计消耗；默认有效执行时间为 43,200 秒（12 小时），等待用户期间暂停计时。
在调用前检查执行时间和终止请求，调用后累计真实 usage；单次模型调用的输出限制仍保留。
usage 缺失或中断后存在未完成记账时标记统计不完整，已知消耗继续累计，不因此停止任务。
兼容字段 `max_tokens` 以及旧任务保存的累计 token 限额均不再生效，预算摘要中该值为 `null`。
执行时间耗尽时不额外运行最终验收，最后产物可能尚未检查。

注入自定义阶段回调时，回调内模型调用必须使用 `budget_model` 或 `current_budget` 记账；
外部 MCP 服务、Skill 启动的独立程序若自行调用模型，其供应商费用不在本地模型 usage 的可观测范围内。

`task.json` 保存配置、状态历史、确认凭据、预算摘要、版本和评估索引；
`briefs/revision-N.json` 保存各版 Brief，`budget/calls/` 保存调用消耗。
`rounds/N/` 保存原始 `review/report.json`、`evaluation_report.json` 和需要修改时的 `edit_plan.json`。
问题仍使用报告内的 `issues`、`instruction_issues` 字段。

再次调用同一目录时复用已提交结果，不重新生成整份 PPT。
中断的生成/修改先查 Adapter 已成功登记的产物；无法确认结果则停止，避免重复执行。
旧任务保留历史文件并进入 Brief 确认，新评估写入后续轮次；不会补造旧用户确认记录。
已终止任务只返回持久化结果；如需重新尝试或更换配置，使用新任务目录。

当前默认评估仍为 PPTX 文本重建 HTML 后的内容与指令检查。
`COMPLETED` 只代表该检查范围内通过，不代表原 PPTX 的真实视觉排版已通过联合验收。
