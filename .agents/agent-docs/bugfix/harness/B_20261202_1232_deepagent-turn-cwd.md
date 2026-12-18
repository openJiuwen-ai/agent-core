---
id: B_20261202_1232_deepagent-turn-cwd
title: Restore the configured workspace on independent DeepAgent turns
type: B
author: wangjianyu

modules:
  - openjiuwen/harness
  - openjiuwen/core/sys_operation
  - openjiuwen/core/events
  - openjiuwen/agent_teams/worktree
files:
  - openjiuwen/harness/deep_agent.py
  - openjiuwen/core/sys_operation/cwd.py
  - openjiuwen/core/events/ops_impl/runtime.py
  - openjiuwen/agent_teams/worktree/lifecycle.py
  - openjiuwen/harness/tools/worktree/session.py
  - tests/unit_tests/harness/test_deep_agent.py
  - tests/unit_tests/harness/test_deep_agent_nested_cwd.py
  - tests/unit_tests/harness/test_deep_agent_host_cwd.py
  - tests/unit_tests/harness/test_deep_agent_worktree_handoff.py
  - tests/unit_tests/harness/goal/test_goal_start_lifecycle.py
  - tests/unit_tests/core/events/test_fs_ops_events.py
  - tests/unit_tests/agent_teams/test_spawn_manager_worktree.py
designs: []
design_note: Restores the configured directory contract across turns using the existing task-local state.
---

# Restore the configured workspace on independent DeepAgent turns

## Observed behavior

A host submitted two turns for one conversation to the same event loop. The first
turn loaded a skill in the main agent's configured workspace. In the independently
submitted follow-up, the same agent could no longer see that workspace. Both
`invoke` and `stream` reproduced the directory mismatch with a simulated backend.

## Cause and change

Lazy initialization ran once per agent instance. Its directory binding lived in the
task context, so a later task could see the initialized flag without ever receiving
the original binding. The main agent's early return left that task without its
configured directories.

Each configuration retains its resolved initial directories, including the team
workspace established by initialization. Independent calls bind a fresh copy before
running turn callbacks. Child tasks of the same agent keep its active worktree.
A nested call to another initialized agent can keep the caller's working directory
inside an active worktree when both agents use the same project and the worktree
is inside the callee's configured working directory. The callee retains its own
project, workspace and team directories. Each agent keeps its own worktree session
and default worktree name. The caller regains its directory and session bindings
after a return, an exception, and between streamed chunks.

At first initialization the agent binds its configured directories before running
startup rails. On a later turn the host can use `init_cwd` to supply a full binding
(including absent optional roots), or use individual setters to override selected
layers. Temporary event and worktree operations restore their caller on exit.
Replacing a task completion rail keeps the active directory binding. Each
configuration captures its initial directory values once, so a later independent
turn can still use the configured defaults after the rail is replaced.

When the host seeds a turn, the agent works on its own copy of the directory
values. A getter that observes an empty context leaves the first turn's normal
binding behavior intact. The host can supply its current worktree management
session to the main agent. A call to another agent gets its own management
session even if the parent temporarily replaced its directories with
`scoped_cwd`. Across multiple nested agents, each recipient independently
checks whether it can use the offered worktree path.

## Regression coverage

Tests observe directory identities from a rail reached through the public agent
entry points. They exercise a second independently submitted turn, an inherited
worktree, an intervening agent, an explicit host override and reconfiguration.
On upstream develop `0214436a` and PyPI `0.1.21`, four of the six cases failed.
The related Swarm scheduler change is tracked separately.

Additional cases exercise a host-bound parent delegating to a child through
normal return, error, stream yield and early close. A three-agent chain checks
both a shared worktree and a leaf pinned to a different directory. On the
previous PR head `8202268bd`, seven of these ten review cases failed.

A goal lifecycle regression also verifies that a replacement rail and its caller
retain the active worktree directory, and that a fresh task takes the original
configured directory. The case failed after merging `develop@d01e1624` and passed
after keeping directory initialization state with the configuration's binding.

[Core issue #3351](https://github.com/openJiuwen-ai/agent-core/issues/3351) ·
[Swarm issue #7381](https://github.com/openJiuwen-ai/jiuwenswarm/issues/7381)
