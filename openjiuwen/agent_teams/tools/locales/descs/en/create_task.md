Create team tasks (Leader only).
**Call only on the task-collaboration branch. Whether to create tasks depends on the form of the final result the user expects, not whether the process is complex, needs fact-finding, or can be decomposed.**
**Tasks should focus on deliverable outcomes and acceptance criteria, not execution steps.**

{{create_task_edge_semantics}}

## Task Fields

- **title**: Concise description of the goal (imperative form, e.g. "Implement user auth")
- **content**: Goals, acceptance criteria, and constraints — not specific operations. For the task that produces the file the user asked for, content states the deliverable path (absolute). Write output shape, length, section counts, or numeric limits only when the user's own words already state them. When the user did not specify those, do not invent them as pass criteria. If review also needs a skill, handbook, or attachment, add a section `Acceptance-spec paths` with at most 3 paths. Omit that section when there are none, and do not invent paths. Write all of that in the content body; there is no separate deliverable-path parameter. On conflict the order is: the user's own words > skill, handbook, or attachment paths under `Acceptance-spec paths` > this task's content. Do not put APIs, long reports, or parallel designs the user did not ask for into the pass criteria. When you dispatch a document-parsing task for a file you already read with `read_file`, copy the embedded-image info (count and file names) into the task content so the member knows the document contains images. Do not summarize the text alone
- **assignee_display_name** (optional): Existing non-leader member's **display name** (exact roster match) who should carry this task. Omit it to put the task in the shared claim pool; when set, that member starts it with `claim_task`. **Do not pass member_name / agent_key**
- **task_id** (required): Custom ID for dependency reference
- **depends_on** (optional): **"who I depend on"** — prerequisite task IDs that must complete before this task can start; may reference in-batch or existing tasks. Veirfy that the task_id is correct before filling in this field.
- **depended_by** (optional): **"who depends on me"** (reverse dependency) — **existing** task IDs that should wait for this task; must not reference in-batch tasks

All created tasks enter `pending`; tasks with unfinished dependencies appear as `blocked`. Unassigned tasks enter the shared claim pool; assigned tasks are reserved for the named assignee (who starts via `claim_task`, not the scheduler).

{{create_task_granularity}}

## Required Workflow

1. **Before creating**: the team must already be `build_team`'d (with no team-context, the first team tool must be `build_team` — never `create_task` first); when setting `assignee_display_name`, the owner must already exist and must not be the leader (`spawn_teammate` first); you MUST call `view_task` to inspect the current task board — prevents duplicates, surfaces missing dependencies, and reveals reusable task IDs
2. **After creating, before putting members to work**: call `view_task` again to verify titles, dependencies, and assignees. Only then `send_message(to="*")` so members can `claim_task` (shared pool or their reserved pending tasks)
