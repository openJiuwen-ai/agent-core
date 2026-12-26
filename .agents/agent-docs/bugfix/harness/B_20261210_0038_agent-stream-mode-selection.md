---
id: B_20261210_0038_agent-stream-mode-selection
title: Agent stream subscriptions returned unselected writer channels
type: B
author: wangjianyu
author_email: wangjianyuweg@gmail.com
modules:
  - openjiuwen/harness
  - openjiuwen/core/runner
  - openjiuwen/core/single_agent
files:
  - openjiuwen/harness/deep_agent.py
  - openjiuwen/core/runner/runner.py
  - openjiuwen/core/session/stream/base.py
  - openjiuwen/core/single_agent/agents/react_agent.py
  - tests/unit_tests/harness/test_agent_stream_modes.py
designs: []
design_note: Restores the existing native stream subscription contract.
---

# Agent stream subscriptions returned unselected writer channels

## Downstream observation

A billing-support application was evaluating the SDK for a browser event stream.
Its chat view needed answer updates, while tool-assisted reports required host
validation before display. A consumer requesting only `BaseStreamMode.OUTPUT`
received a `TraceSchema` alongside its `OutputSchema`. This observation came
from an SDK integration test using synthetic events and in-memory session state.

## Cause and correction

The native ReAct stream read every frame from the Session. The single-round
DeepAgent delegated to that stream. The task loop discarded the selection and
read the same queue directly. The local Runner also left the argument out of
its call to a native agent.

Select by the native writer envelope at delivery. A display label such as
`answer` can appear on several channels. DeepAgent consumes the full stream for
turn events, rails and state persistence, and knows that the terminal answer it
finalizes belongs to OUTPUT, including the supported dictionary representation.
An explicit empty subscription still drains the turn. Runner forwards the
option to local implementations accepting it and preserves older short signatures.

## Regression evidence

The same OUTPUT/TRACE fixture ran against official wheels 0.1.20 and 0.1.22
and develop `e98ccc30fd2b`. In each build, direct ReAct, single-round DeepAgent
and task-loop DeepAgent returned both frames for each single-channel selection.
All three default controls returned both as expected.

The regression cases exercise the public APIs with real Session writers and
deterministic producers. They check native envelope types, ordering, turn
completion when OUTPUT is hidden, legacy terminal metadata, and a short-signature
agent called through Runner. See [the DeepAgent stream contract](../../specs/harness/S_02_deep-agent-architecture.md).

A writer channel can contain several application event types. Browser event
selection and report validation remain the responsibility of the host.
