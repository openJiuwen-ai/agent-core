Task {{task.task_id}} ({{task.title}}) was submitted for review, but none of its reviewers ({{task.reviewer}}) is an executable team member, so the review cannot proceed.

Please do one of the following:
1. Reassign the task's reviewers to current team members with `update_task` (the assignee and the leader cannot review);
2. Or cancel the task.

After reassignment the new reviewers receive the review request. Task status: {{task.status}}; author: {{task.assignee}}.
