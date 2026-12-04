---
id: B_20261202_1232_deepagent-turn-cwd
title: Restore the configured workspace on independent DeepAgent turns
type: B
author: wangjianyu
author_email: wangjianyuweg@gmail.com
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
  - tests/unit_tests/harness/test_deep_agent.py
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
running turn callbacks. Children that inherit an active worktree continue to use it.
A host can still supply an explicit runtime directory. Temporary event and worktree
operations restore their caller's original context binding on exit.

## Regression coverage

Tests observe directory identities from a rail reached through the public agent
entry points. They exercise a second independently submitted turn, an inherited
worktree, an intervening agent, an explicit host override and reconfiguration.
On upstream develop `fe5eac57` and PyPI `0.1.21`, four of the six cases failed.
The related Swarm scheduler change is tracked separately.

[Core issue #3351](https://github.com/openJiuwen-ai/agent-core/issues/3351) ·
[Swarm issue #7381](https://github.com/openJiuwen-ai/jiuwenswarm/issues/7381)
