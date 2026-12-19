---
name: consult-reference-models
description: Consult read-only reference models by default before committing to a consequential approach, task decomposition, or diagnosis once basic context is available, even when confident in the current plan. Also consult when evidence conflicts, reasoning stalls, or an important reasoning gap remains before delivery. Use when consult_reference_models is available.
---

# Consult Reference Models

Reference models provide independent, read-only candidate proposals. You remain
responsible for choosing the approach, verification, tool use, and completion.

## Asking a Specific Question

The tool accepts an optional `question` string. Use `{}` to review the current
task, or pass `{"question": "Which invariant should the next test verify?"}`
for a focused consultation. The question narrows the consultation; it does not
replace the user task. The configured context policy determines which history
is provided. A UI `call_goal` label does not supply the consultation question.

## When to Consult

**Default to consulting before a consequential choice becomes costly to revise.**
Use the checkpoints below once the goal, key constraints, and necessary facts
are available. Gather only essential missing context; a complete investigation
is not a prerequisite.

- **Early direction:** A choice of implementation approach, task decomposition,
  or diagnostic hypothesis could materially affect the outcome or rework cost.
  Consult before substantial implementation or extended investigation along a
  single hypothesis. Having a viable plan or confidence in it is not sufficient
  reason to skip this checkpoint. Do not wait for failed attempts or an exhaustive
  list of alternatives.
- **Reassessment:** New evidence challenges the current explanation, or competing
  approaches imply materially different next steps. Consult before committing
  further to the current direction.
- **Stalled reasoning:** Attempts no longer reduce the central uncertainty.
  Seek a different hypothesis or discriminating next step; repeated failures are
  not a prerequisite.
- **Before delivery:** Available checks leave a consequential inference,
  alternative explanation, or overlooked risk unresolved. Seek a critique of
  the reasoning; still perform the required tests and factual checks yourself.

Choose checkpoints from the task's needs. Do not consult automatically at
startup, after a fixed number of steps, or simply because a task is long.

## When to Continue Directly

Continue directly for simple tasks, routine mechanical actions, or choices
already resolved by sufficient evidence. If one focused lookup or test can
resolve the central choice, do that first. A clear next operation does not by
itself resolve a consequential choice of approach. For missing user preferences
or authorization, use the normal clarification process; references cannot
supply either.
