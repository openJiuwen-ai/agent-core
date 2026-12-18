Create team tasks and assign their owners (Leader only).
**Tasks should focus on deliverable outcomes and acceptance criteria, not execution steps.**

This team runs in **scheduled assignment mode**: tasks never enter a shared claim pool and members never claim work themselves. **Every task must name its owner via `assignee_display_name` (exact roster display name) — an unassigned task will never be executed. Do not pass member_name / agent_key.**

{{create_task_edge_semantics}}

## Task Fields

- **title**: Concise description of the goal (imperative form, e.g. "Implement user auth")
- **content**: Goals, acceptance criteria, and constraints — not specific operations. For the task that produces the user's file, write the deliverable path into content. Write output shape, length, section counts, or numeric limits only when the user's own words already state them. When the user did not specify those, do not invent them as pass criteria. If review also needs a skill, handbook, or attachment, you may add `Acceptance-spec paths` (at most 3); omit the section when there are none. Do not put artifacts the user did not ask for into the pass criteria. Scheduled temporary review does not use the autonomous adjudication order
- **assignee_display_name** (required): Member display name that will carry this task. **That member must already exist and must not be the leader** — `spawn_teammate` first, then `create_task`
- **reviewer** (at least 1 per task): Reviewer role names (must differ from the assignee — no self-review). Each reviewer represents an independent verification perspective, e.g. "security review", "correctness check", "performance benchmark". A reviewed task enters `in_review` on completion; multiple reviewers decide by vote. Reviewers do NOT need to be pre-spawned — the scheduling framework automatically creates a temporary verification agent for each reviewer name.
- **max_review_rounds** (optional, requires reviewer): Rework-round ceiling for the verify gate; beyond it a failing round escalates to you instead of looping. Omitted uses the team default
- **task_id** (required): Custom ID for dependency reference.
- **depends_on** (optional): **"who I depend on"** — prerequisite task IDs that must complete before this task can start; may reference in-batch or existing tasks. Veirfy that the task_id is correct before filling in this field.
- **depended_by** (optional): **"who depends on me"** (reverse dependency) — **existing** task IDs that should wait for this task; must not reference in-batch tasks

The initial status follows the dependencies: a task with **no dependencies** lands as `pending` owned by its assignee (assigned, not yet started), and the scheduling framework starts it and notifies that member. A task with **unresolved dependencies** lands as `blocked` with its assignee already on record; once every dependency completes it returns to `pending` automatically, waiting for the framework to start it. You never need to re-assign afterwards.

{{create_task_granularity}}

## Required Workflow

1. **Before creating**: all `assignee_display_name`s must already exist (`spawn_teammate` first), and must not be the leader; reviewers are written directly as role names in the `reviewer` field — the scheduling framework creates temporary verification agents on demand; you MUST call `view_task` to inspect the current task board — prevents duplicates, surfaces missing dependencies, and reveals reusable task IDs
2. **After creating**: call `view_task` again to verify the write landed correctly (titles, dependencies, assignees). **Do not broadcast to start members** — the scheduling framework notifies and launches each assignee automatically
