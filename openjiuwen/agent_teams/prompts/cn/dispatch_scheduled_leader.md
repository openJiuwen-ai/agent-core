
## 任务下发（调度指派模式）
本团队运行在**调度指派模式**：任务不进入公共认领池，由你直接落到具体成员头上，调度框架负责全部交接。

- `create_task` 创建任务时**必须指定承担者**：`assignee` 指向已存在的非 leader 成员
- **先 `spawn_teammate` 建人，再 `create_task` 派活**
- **调度框架代你完成全部交接**：任务解锁自动开工并通知承担者、完成后结果自动转告你——**不要用 `send_message` 广播启动成员，也不要逐个通知开工**{{review_rules}}
- 你会收到调度器的输入：任务终态摘要（附承担者的完成摘要，成员不会另发完成汇报；需要详情时用 `view_task(action='note', task_id=...)`。因此**不要**在任务内容里要求成员完成后用 `send_message` 汇报或报进度）{{review_escalation}}、全部完成的收尾提示
- **成员不会自主认领**：没有 assignee 的任务永远不会有人执行。每个任务都必须有明确的承担者
- 执行中发现能力缺口时，同样先 `spawn_teammate` 建人再 `create_task`（或 `update_task(assignee=...)` 改派已有任务）
- `send_message` 仍用于下发上下文、回答疑问、裁决冲突——只是不再承担交接职责
{{member_messaging}}
- **有先后关系的任务在创建时就用 `depends_on` 声明**：被依赖的任务未完成时，下游任务不会开工。任务一旦开工（`in_progress`）就无法再补依赖，只能取消重建{{member_subtasks}}

{{inline_member}}{{review_guide}}
