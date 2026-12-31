# Third-party agent harness protocol

`openjiuwen.harness_protocol` defines the public Python SPI for a third-party
agent harness hosted by OpenJiuwen. It is independent of single-agent or team
orchestration and of the current Claude Code, Codex, and subprocess runtimes;
those backends migrate separately.

The current contract version is `1.0`.

## Boundary

```text
OpenJiuwen host / runtime adapter
              |
     HarnessProtocol
              |
  Claude Code / Codex / Jiuwen SDK / other harness
```

`HarnessProtocol` is a high-level, multi-turn behavioral contract. A
conforming implementation owns the provider session, accepts concurrent
commands, emits a cycle-long ordered event stream, answers provider-initiated
interactions through host services when required, and publishes recoverable
checkpoints only when it declares that capability.

## Terminology

This protocol uses the following hierarchy consistently:

```text
Session
└── Turn          external input -> stable external output
    └── Step       one Agent Loop cycle
```

Tool calls, commands, file changes, and subagents remain ordinary provider
items; this version does not model the former atomic-action meaning of Step.

`Round` is reserved for a multi-agent collaboration or protocol phase that may
contain turns from multiple agents. The single-agent harness API therefore uses
`turn_id`, `TurnLifecycleEvent`, and `turn_events()`.

## Public concepts

- `HarnessProtocol`: lifecycle, input delivery, abort/pause/resume,
  cycle-long `events()`, finite per-turn `turn_events()`, and checkpoint
  snapshot export.
- `HarnessProvider`: provider-owned configuration validation and
  construction of an unstarted harness.
- `HarnessModelControl`: an optional Protocol next to `HarnessProtocol`.
  `list_models()` probes the provider catalog (`ModelOption`: id, efforts,
  default effort, vendor extensions) on a started or unstarted harness;
  `set_model(ModelSelection)` switches model and/or reasoning effort for the
  following turns. Gated by `HarnessCapability.MODEL_DISCOVERY` /
  `MODEL_SELECTION`; separate so existing `HarnessProtocol` implementations
  stay conformant.
- `HarnessCard`: static identity, protocol version, and optional
  harness capabilities, compatible protocol versions, and required/optional
  host capabilities.
- `HarnessContext`: agent identity plus host services injected at
  `start`, including tools, MCP, hooks, interactions, and checkpoint storage.
- `HarnessEvent`: an event envelope with global ordering and correlation IDs.
  Its payload is provider-neutral; `ProviderEvent` preserves namespaced
  extensions without changing the shared protocol.
- `ModelRequestEvent`: one physical model request of a turn (request messages,
  tool definitions, sampling parameters, reply, response id, time to first
  chunk, finish reasons and per-request usage), emitted only when the host declares
  `HostCapability.MODEL_REQUEST_OBSERVATION`. Usage follows the GenAI
  conventions: `input_tokens` is the whole prompt and cached input is a
  breakdown inside it.
- `HostCapability.MODEL_STREAM_OBSERVATION`: when the host declares it, each
  output item the model writes (reasoning, message, function call) is one
  `ItemLifecycleEvent` sequence with that `item_type`; text and reasoning still
  arrive as `OutputEvent` deltas. Only a model in Responses mode streams these
  updates: with Chat Completions or another API the host gets no model items.
- `HarnessEventCursor`: a closable async cursor that releases the observation
  consumer lease on normal completion or early `aclose()`.
- `EventBufferConfig` and `event_retention`: bounded backpressure with derived
  required/coalescible/best-effort retention classes.
- `harness_event_to_dict` / `harness_event_from_dict`: the stable JSON codec;
  unknown shared event types survive decode/re-encode.
- `TurnResult`: a typed terminal result containing normalized messages,
  convenience output projections, termination/failure, usage, exact monetary
  cost, timing, and provider extension data.
- `HarnessInteractionHandler`: awaited request/response control plane for tool
  approvals, user input, MCP elicitation, dynamic tool calls, and provider
  extensions.
- `HarnessHookDispatcher`: lifecycle policy callbacks. Hooks are not the SDK's
  general request/response channel.
- `HarnessCheckpoint` and `HarnessCheckpointSink`: versioned, monotonically
  ordered provider state and an idempotent durable push path.
  `export_checkpoint()` remains available for snapshots.

## The three planes

```text
observation: Harness -> events() -> host consumer
interaction: Harness -> interaction handler -> response -> Harness
hooks:       Harness -> lifecycle hook -> policy result -> Harness
```

An event consumer never returns approval or user input. A hook event is only an
observation of a hook invocation. Provider SDK requests that block execution
must use `HarnessInteractionHandler`.

## Continuous and per-turn streams

The observation channel has two alternative consumption views, following the
Claude SDK distinction between continuous messages and one response:

```python
# Simple request/response workflow: correlate acceptance to its finite turn.
receipt = await harness.send(input)
async for event in harness.turn_events(receipt.turn_id):
    consume(event)

# Long-running host workflow: crosses turn boundaries, ends at stop.
async for event in harness.events():
    consume(event)
```

Both methods consume the same logical single-consumer stream. They are not
independent subscriptions and must not run concurrently. Repeated
Without a turn ID, `turn_events()` calls consume consecutive turns. A supplied
turn ID validates the next unconsumed turn; it is not an out-of-order selector.
Concurrent runtimes consume `events()` and group by receipt turn ID instead of
skipping intervening turns. `PAUSED` and `RESUMED` are
non-terminal transitions and do not close the iterator. The terminal event is
included so the caller receives the complete `TurnResult` before the iterator
ends. A second active iterator must fail with `HarnessStateError`.

## Minimal shape

```python
from openjiuwen.harness_protocol import (
    HarnessCard,
    HarnessProtocol,
    HostCapability,
)


class MyHarness:
    card = HarnessCard(
        name="my-agent",
        implementation_version="1.0.0",
        required_host_capabilities=frozenset({HostCapability.TOOL_APPROVAL}),
    )

    # Implement every member of HarnessProtocol.


# Structural presence only; behavioral contract tests are still required.
# assert isinstance(MyHarness(), HarnessProtocol)
```

## Required invariants

1. Public commands are concurrency-safe and state transitions have one logical
   writer inside the harness.
2. `start` creates one cycle and settles in `HarnessState.IDLE`; idempotent
   `stop` closes events and settles in `TERMINATED`.
3. `events()` is the full-cycle stream; `turn_events()` is the finite next-turn
   view. They share one consumer, and envelope sequence numbers remain
   strictly increasing across every payload type.
4. Every turn emits one `STARTED` and exactly one matching terminal event.
   Pause/resume keeps the same turn ID and is not terminal. Every terminal
   event carries a `TurnResult` with the corresponding status.
5. `send` acknowledges acceptance without waiting for the turn to finish and
   returns the accepted input's turn ID. Steering returns the active turn ID.
6. Unsupported optional behavior raises
   `UnsupportedHarnessCapabilityError`; it must not silently succeed.
7. Awaited provider requests use `context.interactions`; events are observation
   and hooks are lifecycle policy callbacks.
8. Checkpoints are provider-owned, versioned, JSON-serializable, scoped to one
   `agent_id`, and carry an idempotency ID plus monotonic sequence. The
   sink rejects stale or failed compare-and-set writes.
9. Interaction responses match both the request ID and request type. Requests
   may declare a deadline; abort and stop cancel all pending interactions.
10. Output blocks have stable IDs, channels, indexes, and explicit
    DELTA/SNAPSHOT/FINAL operations. Terminal messages are authoritative;
    `final_output` is a convenience projection.
11. Provider startup validates the host protocol version and every required
    fine-grained host capability before doing work.
12. Events carry host-session/agent scope. `correlation_id` groups a logical
    trace; `causation_ids` lists every exact input/request that caused an event.
13. JSON data is recursively validated and frozen. Event buffers are bounded;
    required events never drop, and cursors expose idempotent `aclose()`.
14. Wire transport uses the official discriminator-bearing codec and preserves
    unknown event types and schema versions.
15. Environment values, credentials, and provider client objects must never be
   copied into events, checkpoints, exceptions, or logs.
16. When the host declares `MODEL_REQUEST_OBSERVATION`, every model request of a
    turn is reported by one `ModelRequestEvent` before any item it caused and
    before the turn's terminal event; caused items list its `request_id` in
    `causation_ids`. A request the provider could not observe is still reported
    from its reply with `input_observed=False`.
17. `set_model` never changes the model of a running turn: it applies at once
    while idle, otherwise before the next turn starts, and survives provider
    reconnects within the cycle. `list_models` issues no model request.
18. When the host declares `MODEL_STREAM_OBSERVATION` and the model runs in
    Responses mode, every model output item is one `ItemLifecycleEvent`
    sequence: `STARTED`, `UPDATED` only for function-call arguments (sent in
    batches), and exactly one `COMPLETED` whose `data["status"]` says how it
    ended, also when the stream breaks, is stopped or the turn ends. Without
    the capability a host sees none of them, and a model on Chat Completions
    or another API gives none.

## Documents

- Third-party development guide:
  `docs/dev/harness_protocol_integration.md`
- Long-lived protocol specification:
  `openjiuwen/harness_protocol/SPEC.md`

Built-in implementations live in `openjiuwen.harness_providers`
(`native` DeepAgent, `claudecode`, `codex`, `dsh`) together with
`HarnessIOAdapter`, which projects this protocol onto the DeepAgent-style
input/output contract, and `create_harness`, which builds a provider from an
AgentTemplate manifest. `agent_teams.external.member_runtime` composes that
adapter into the team `MemberRuntime` behavior; the team spawn path builds
Claude Code and Codex members on these providers.
