# openjiuwen.harness.rails

Built-in guardrails that hook into the `DeepAgent` lifecycle. Rails are registered via `DeepAgent.add_rail()` or through the `rails` parameter in [`create_deep_agent`](../factory.md#function-openjiuwenharnesscreate_deep_agent).

## Overview

| Rail | Description |
|---|---|
| `DeepAgentRail` | Base rail class for `DeepAgent`-specific lifecycle hooks. |
| `ContextEngineeringRail` | Manages context window by compressing or offloading older messages. |
| `SysOperationRail` | Registers the file-system and shell tools (read/write/edit file, glob, grep, list files, bash). `read_only=True` removes only the write/edit/code tools; bash can still change files, so add `allow_shell=False` for an agent that must not modify the workspace (e.g. a reviewer). |
| `HeartbeatRail` | Emits periodic heartbeat events during long-running loops. |
| `MemoryRail` | Integrates long-term memory read/write into the agent loop. |
| `JiuwenMemoryRail` | Integrates a host-provided memory provider and combines interrupted requests with user answers before syncing a turn. |
| `ProgressiveToolRail` | Dynamically loads and unloads tools based on relevance to the current task. |
| `SecurityRail` | Applies security policies such as command allowlists and path validation. |
| `SkillUseRail` | Discovers skills with lazy `auto_list` and `all` modes; combined with the agent-level `tools`/`mcps`, enables skill-gated on-demand tool disclosure (registration-side `skill_gated` declares the hiding, `metadata.include_tools` in `SKILL.md` declares the pre-activation); supports directly configured ReActAgent instances, see [usage and example](../../../Advanced%20Usage/Agent%20Skills.md#lazy-skill-loading-with-a-directly-configured-reactagent) and [Skill-Gated Tool Disclosure](../../../Advanced%20Usage/Skill-Gated%20Tool%20Disclosure.md). |
| `SkillEvolutionRail` | Evolves existing regular skills from trajectories or user requests, with optional approval before `EvolutionStore` persistence; active review runs through the rail-owned `evolve_review_task`. |
| `SubagentRail` | Manages sub-agent spawning via `enable_async_subagent` flag — sync mode registers `TaskTool`, async mode registers `session` tools. |
| `TaskCompletionRail` | Evaluates whether the current task is complete and triggers the stop condition. |
| `ContextEvolutionRail` | Persists and retrieves task-specific memory across iterations. |
| `TaskPlanningRail` | Generates and maintains a structured task plan during the loop. |
| `AskUserRail` | Pauses the loop to ask the user a clarifying question (interrupt). |
| `ConfirmInterruptRail` | Requires user confirmation before executing sensitive operations. |
| `TeamSkillCreateRail` | Auto-detects multi-agent collaboration patterns and suggests team skill creation. |
| `TeamSkillEvolutionRail` | Evolves existing team skills using aggregated team trajectories and approval-governed experience records. |
| `TeamSkillRail` | Compatibility alias for `TeamSkillEvolutionRail`; evolves existing team skills using aggregated team trajectories and approval-governed experience records. |
| `TrajectoryRail` | Archives one canonical trajectory for each completed Agent invoke. |
| `MultimodalContextSummarizerRail` | Replaces images in older screenshot user messages with a fixed placeholder (`ARCHIVED_SCREEN_PLACEHOLDER`), keeping the latest `screenshots_to_keep` (default 3). Messages whose `name` is in `protected_user_message_names` are never replaced. Used by the desktop sub-agent. It also stops sending files, audio and video from older model steps. Parallel tool results count as one step. With `tool_images_only=True`, only tool images and attachments in tool messages count toward these limits. |

## Rail Lifecycle

Each rail can implement one or more of the following hooks:

- **before_round**: Called before the inner `ReActAgent` starts a round.
- **after_round**: Called after the inner agent completes a round.
- **before_tool_call**: Called before a tool is executed.
- **after_tool_call**: Called after a tool returns.
- **on_init**: Called once when the agent is configured.
- **on_complete**: Called when the task loop finishes.

Rails are executed in registration order. A rail may short-circuit by returning a signal (e.g. force-finish, interrupt) that prevents subsequent rails and the round itself from running.

## External Memory for Interactive Turns

When mounted with `AskUserRail`, `JiuwenMemoryRail` or `JiuwenMemoryCodingRail` combines the original request, user follow-ups,
and accepted answers into one logical turn. It submits one `sync_turn` after the final reply, buffering
across intermediate interrupts. Resume with the same Session or `conversation_id`.
New tasks do not inherit material from completed turns.

Buffered user text is limited to 16,000 characters. Truncation retains the ends of the original request
and recent complete answers that fit, with an explicit truncation marker. Each Work rail or Coding
agent buffers up to 128 sessions; entries inactive for 30 minutes are evicted on subsequent foreground invocations.
Coding agents keep separate pending turns even when sharing a provider; unmounting clears only
that agent’s buffer. Buffers are not persisted and cannot be recovered after rail reconstruction,
process restart, or Work’s `end_session()`. Existing provider extraction, timeout, and failure handling still apply.

## Online Skill Evolution

Regular skill and team skill evolution share the downstream lifecycle:

```text
signals -> local apply preview -> pending approval or auto-approved -> EvolutionStore persistence -> projection
```

Prefer configuration helpers to wire shared review dependencies:

- `configure_skill_evolution(...)` for regular skill evolution.
- `configure_skill_evolution(..., team=True)` for team/swarm evolution.
- `configure_skill_evolution_runtime(...)` for an Agent that is already initialized.
- `unconfigure_skill_evolution(...)` to remove the configured evolution stack.

- See [`skill_evolution_rail`](./evolution/skill_evolution_rail.md) for regular `SkillEvolutionRail`.
- See [`team_skill_evolution_rail`](./evolution/team_skill_evolution_rail.md) for `TeamSkillCreateRail`, `TeamSkillEvolutionRail`, and the `TeamSkillRail` compatibility alias.
- See [`trajectory_rail`](./evolution/trajectory_rail.md) for per-invoke canonical trajectory archival.
- Evolution host events are buffered as `OutputSchema` objects. The canonical drain API is `drain_pending_host_events()`; `drain_pending_approval_events()` is a compatibility wrapper.
