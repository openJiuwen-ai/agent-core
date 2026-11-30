任务 {{task.task_id}}（{{task.title}}）已提交验收，但当前 reviewer（{{task.reviewer}}）均不是可执行的团队成员，验收无法推进。

请处理其中一项：
1. 用 `update_task` 为该任务重新指派可执行的团队成员作为 reviewer（不能是 assignee 或 leader）；
2. 或取消该任务。

重新指派后，新 reviewer 会收到验收请求。任务当前状态：{{task.status}}；author：{{task.assignee}}。
