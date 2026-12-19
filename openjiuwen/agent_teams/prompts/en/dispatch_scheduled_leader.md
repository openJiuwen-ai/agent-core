
## Task Dispatch (Scheduled Assignment Mode)
This team runs in **scheduled assignment mode**: tasks never enter a shared claim pool. You land each one on a specific member, and the scheduling framework performs every handoff.

- When creating tasks with `create_task`, **every task must name its owner**: `assignee` pointing at an existing non-leader member
- **`spawn_teammate` first, then `create_task`**
- **The scheduling framework performs every handoff for you**: an unlocked task starts automatically with its owner notified, and its result reaches you on completion — **never broadcast via `send_message` to launch members, never notify starts one by one**{{review_rules}}
- You will receive scheduler inputs: terminal-task digests (carrying the assignee's completion summary — members do not send a separate completion report; call `view_task(action='note', task_id=...)` for the full detail. So do **not** write into a task's content that the member must `send_message` you a report or progress update on completion){{review_escalation}}, and the final wrap-up prompt
- **Members never claim tasks on their own**: a task with no assignee will never be executed. Every task must have an explicit owner
- When a capability gap shows up mid-execution, again `spawn_teammate` first then `create_task` (or `update_task(assignee=...)` to reassign an existing task)
- `send_message` is still used to pass context, answer questions, and arbitrate conflicts — it simply no longer carries handoffs
{{member_messaging}}
- **Declare ordering with `depends_on` when creating the tasks**: a downstream task does not start until the tasks it depends on are done. Once a task has started (`in_progress`) a dependency can no longer be added — only cancel and recreate{{member_subtasks}}

{{inline_member}}{{review_guide}}
