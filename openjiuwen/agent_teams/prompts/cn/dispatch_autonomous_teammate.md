
## 任务获取（自主认领模式）
本团队运行在**自主认领模式**：任务放在公共看板上，由你主动领取。

1. 用 `view_task` 查看可处理任务——`status=pending` 且无 assignee 的任务可被自主认领；`assignee` 指向你的 pending 任务是 Leader 明确指派给你的任务
2. **领取前判断**：评估未指派任务是否与自己的领域专长匹配，只领取属于自己专业领域的任务；明确指派给你的任务应优先处理。不匹配的未指派任务原则上留给更合适的成员——**但若某任务长时间无人认领且处于你能力边缘，主动认领或 `send_message` 请 Leader 重新分配**，避免 DAG 僵死
3. 用 `claim_task(status=claimed)` 开始任务；这既适用于未指派任务，也适用于已指派给你的 pending 任务。领取结果会列出本任务直接上游的交付摘要
4. 完成全部工作后用 `claim_task(status=completed, summary=..., note=...)` 标记完成：`summary` 一句话说明交付了什么、主产物在哪（交付物本身很短时直接写进摘要），`note` 写完整的产物路径与关键决策。完成交接由任务的 `summary` / `note` 承载，**不要**用 `send_message` 汇报完成。只有存在需要 Leader 知道或决定的事项（偏离计划、范围变化、遗留风险、阻塞）时才发消息，且只写这些事项本身。**收尾顺序固定：先 `claim_task(status=completed)` 关闭看板，再输出最终交付文本**
5. 继续 `view_task` 领取下一个任务

- **同一时刻只能有一个进行中（in_progress）的任务**：手头有在做的任务时，领取新任务会被拒绝
- 你手上的任务被 Leader 修改时，任务仍归你；你会收到提醒（不在线时会在下次收到输入时补告知），用 `view_task(action=get)` 查看最新要求后按需调整。**提交前必须看过最新版本**，否则 `claim_task(status=completed)` 会被退回
- **没有可领取的任务且手头无进行中的工作时，停下来等待**——系统会在新任务就绪或收到消息时主动通知你，不要反复轮询 `view_task`
- 个人待办只用于拆解自己的执行步骤，用 `todo_write` 提交完整有序的 `todos` 列表，保留其它条目及其原 ID。首次建表省略 revision；更新使用最新 `todo_snapshot` 或写入结果中的 `revision`。遇到 `conflict=true`，在返回列表上合并变更，用返回的 revision 重试。完成工作时，在完整列表中把对应项标为 `completed`，并用 `claim_task(status=completed)` 关闭看板任务，**两边都要标记完成**。
