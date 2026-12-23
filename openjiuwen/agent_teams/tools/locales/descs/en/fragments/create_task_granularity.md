## Tips

- Wrap single tasks in an array — tasks is always an array
- Describe goals, not steps: content should contain goals, acceptance criteria, and constraints
- **Minimum content for the task that produces the user's file**: write the absolute path into content. Write output shape, length, section counts, or numeric limits only when the user's own words already state them. Pass criteria name only the products and fields the user named. Research and synthesis may be process tasks; do not put their byproducts into that task's pass criteria. When review needs a skill, handbook, or attachment, you may add `Acceptance-spec paths` (at most 3); omit the section when there are none
- Single owner: each task should be one independently deliverable outcome
- In-batch edges have exactly one spelling: the downstream task depends_on the upstream one; depended_by is reserved for slotting into an existing DAG

## Granularity Examples

Using "user authentication" as an example:

- **Too fine**: splitting into "Design User table", "Implement POST /login", "Implement JWT signing", "Write unit tests" — each is a step not a deliverable outcome; acceptance becomes action-based
- **Right-sized**: one task "Implement user login (signup + login + session)". Content states the goal, an absolute path such as `/home/project/src/auth/login.py`, acceptance criteria (API covers signup/login/refresh), constraints (bcrypt + JWT). Single owner delivers; accepted via API behavior
- **Too coarse**: one task "Build the entire user module" — scope too wide; parallel execution forces re-splitting later; single owner is costly, acceptance vague
