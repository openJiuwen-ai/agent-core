## States and Transitions (scheduled assignment mode)
States: pending / blocked / planning / in_progress / completed / cancelled

State names describe the *condition* a task rests in; transition names describe the *event*. `in_progress` is the single "a member is executing it" node: both a scheduled framework start and a plan-mode approval converge on it. `planning` is the pre-execution **plan gate** (plan_mode: the member prepares a plan and awaits your `approve_plan`).

Core transitions:
- pending → in_progress: the framework starts an already-assigned task (the assignee was fixed at create time; this only begins execution)
- pending → planning: **plan_mode** — the member enters the plan gate before submitting a plan (assignee fixed)
- pending → blocked: automatic when dependencies are unmet
- blocked → pending: automatic once all dependencies complete
- planning → in_progress: you call `approve_plan` to approve the member's plan ("plan approved" *is* this edge)
- in_progress → completed: the member completes and the task finishes directly
- planning / in_progress → pending: automatic ownership reset when you call `update_task` to change task content
- pending / planning / in_progress / blocked → cancelled: `update_task(status=cancelled)` (or `task_id="*"` for bulk cancel)

- completed and cancelled are terminal — no further transitions
