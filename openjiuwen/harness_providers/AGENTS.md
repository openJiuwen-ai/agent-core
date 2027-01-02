# harness_providers maintenance guide

`openjiuwen.harness_providers` hosts the built-in implementations of the
provider-neutral `openjiuwen.harness_protocol` SPI plus the two glue layers a
host needs to drive them: the DeepAgent-style I/O adapter and the manifest
factory. Contracts live in `harness_protocol`; nothing here changes them.

## Module map

```
harness_providers/
├── base.py         # SerializedTurnHarness: shared lifecycle / turn queue / interaction / checkpoint skeleton
├── stream.py       # BoundedEventBuffer + BufferedEventCursor (single-consumer, BLOCK backpressure)
├── io_adapter.py   # HarnessIOAdapter: protocol <-> DeepAgent OutputSchema / InteractiveInput contract
├── factory.py      # create_harness(manifest, provider=...) / build_harness_context(...) / resolve_provider
├── skills.py       # Portable bundle copying to CLI project discovery roots; skip/replace conflicts
├── inputs.py       # harness_input_text: HarnessInput -> prompt text
├── mcp_naming.py   # mcp_tool_naming_preamble: the <mcp-tools> declaration each provider leads its prompt with
├── jsonsafe.py     # to_json_safe: vendor objects -> protocol JSON values
├── trajectory.py   # HarnessTrajectoryRecorder: protocol events -> trajectory spans (host glue, like io_adapter)
├── telemetry/      # otlp_receiver.py: process-wide loopback OTLP receiver shared by providers
├── native/         # DeepAgentHarness over the in-process DeepAgent interaction loop (+ NativeHarnessProvider)
├── claudecode/     # ClaudeCodeHarness over claude-agent-sdk (config / options / mapping / failure_classifier / observation / lifecycle)
├── codex/          # CodexHarness over openai-codex (config / options / mapping / failure_classifier / observation / rollout_trace)
└── dsh/            # DshHarness over deepseek-harness (moved from agent_teams.external.dsh; see dsh/AGENTS.md)
```

Built-in provider names accepted by the factory: `native`, `native_v2`, `claudecode`, `codex`, `dsh`.
Third-party providers resolve after them: in-process `register_harness_provider(name, factory)`,
then installed packages declaring an entry point in the `openjiuwen.harness_providers` group
(`HARNESS_PROVIDER_ENTRY_POINT_GROUP`, a stable public name). `available_providers()` lists all.
An installed provider replaced on disk (its `RECORD` digest changed) is reimported by the next
`resolve_provider`: its top-level packages leave `sys.modules`, harnesses already created keep the
old modules, new ones get the new code (F_10).
The provider card names are `deepagent`, `native_v2`, `claude-code`, `codex`, `deepseek-harness`.
`native_v2` is resolved lazily to `agent_teams.harness.protocol_adapter.NativeV2HarnessProvider`;
its implementation stays in the team package and reuses NativeHarness manifest construction.

Design records: spec `.agents/agent-docs/specs/harness/S_19_harness-providers.md`, feature
`.agents/agent-docs/feature-impl/F_20260909_harness-providers-and-manifest-factory.md`, third-party
provider packages `.agents/agent-docs/feature-impl/F_20261010_third-party-harness-provider-packages.md`, team wiring
`.agents/agent-docs/specs/agent_teams/S_27_external-harness-member-runtime.md` and
`.agents/agent-docs/feature-impl/F_20260909_protocol-harness-providers-and-member-migration.md`.

## Invariants

1. **One turn skeleton.** Every provider subclasses `SerializedTurnHarness` and
   implements only `_open_session` / `_close_session` / `_execute_turn` (+
   `_steer` / `_interrupt_turn` when the card declares STEER / abort). The base
   class owns the state machine, the pending queue, `STARTED`/terminal event
   pairing, interaction bookkeeping (`_request_interaction`,
   `_cancel_pending_interactions`) and checkpoint publishing
   (`_publish_checkpoint`, `_restored_checkpoint_data`). Do not re-implement
   these per provider. `_steer` is handed the `message_id` the receipt will
   report, so a provider that labels its outbound message keeps one identity
   from the receipt down to its own transport.
2. **Capabilities are truthful.** A card declares only what the SDK can do
   end to end; unsupported commands raise `UnsupportedHarnessCapabilityError`.
   DSH declares MCP_TOOLS and ENDPOINT_MODELS; Claude Code / Codex declare
   STEER, GRACEFUL_ABORT, PERSISTENT_SESSION, CHECKPOINT, MCP_TOOLS,
   MODEL_SELECTION, MODEL_DISCOVERY, ENDPOINT_MODELS; the DeepAgent harness
   declares STEER and FORCE_ABORT.
3. **Vendor SDKs stay optional.** Config / provider / package imports never
   import a vendor SDK; `_open_session` loads it lazily and a missing SDK
   surfaces as `HarnessError`. Startup failures raise `ProviderStartupError`
   with a normalized `TurnError` so hosts classify without parsing text.
4. **Failure vocabulary is shared.** `TurnError.category` is one of
   `auth_required / quota_exceeded / rate_limited / server_unavailable /
   network_timeout / process_start_failed / sdk_error / unknown`;
   `provider_data` carries `sdk_error_type` / `http_status`. The team
   reliability layer maps this one-to-one.
5. **Provider-private seams do not leak.** `ClaudeCodeHarness(transport_factory=...)`
   is the only constructor-only hook, for hosts that own the SDK transport (ssh).
   Vendor observation channels stay inside the provider: they switch on only
   when the host declares `MODEL_REQUEST_OBSERVATION` and surface as
   `ModelRequestEvent`s. Each provider runs two, split the same way — one
   carries the **content**, the other the **facts**, and where the CLI states
   a fact that statement wins over one derived from the stream. Claude Code:
   request-body logs plus its tool/request telemetry, both through the shared
   loopback receiver; against a third-party endpoint it names no API request
   id on the request span, on the accounting log or on the body logs, so a
   span is claimed by the response body its window covers **and whose
   `query_source` it shares**, and the accounting by the nearest body of that
   same source — a build that does name an id is still paired by it, and
   pairing by arrival order instead would hand each call the previous call's
   first-token latency and cost. The source is what keeps the windows apart:
   the CLI runs calls of its own alongside the conversation's (naming a
   session is one), they overlap, and a conversation call that claimed such a
   window reported a start time before its own request and made the turn's
   inferences read out of order. Codex: the rollout trace (`CODEX_ROLLOUT_TRACE_ROOT`) for
   bodies, because its telemetry carries none, plus that telemetry's OTLP *log*
   events for tool arguments/output/duration/success/truncation, approval
   decisions and the session's resolved settings. Codex's endpoint is used
   verbatim, so it is given the receiver's `/v1/logs` path, `otel.environment`
   carries the per-member source id, and its trace exporter stays off (hundreds
   of internal spans per turn, no observation of its own). Tool items a request
   caused are held until that request is reported and cite it in
   `causation_ids`; a request whose vendor record does not arrive within
   `request_observation_wait_s` is reported from its reply
   (`input_observed=False`). That wait starts once the reply has finished
   streaming (Claude Code: `message_stop` or the next top-level message), not
   at its first content block, because the response body is logged only after
   the whole call. A tool call the vendor never announces as an item
   (Codex answers its own tool search, and a code cell that invokes nothing) is
   reported from the response that made it and the request that read its
   result, between those two requests. Codex states first-token latency on
   `codex.sse_event` when a response completes, naming no response, so it is
   claimed by the inference whose window it lands in. That report crosses the
   telemetry channel while the rollout record is tailed from a file, so the
   two race: the CLI is asked to flush its batches every 100ms
   (`OTEL_BLRP_SCHEDULE_DELAY`), which brings the report within tens of
   milliseconds, and a finished inference waits that long for it rather than
   the second the default batch delay would cost (`codex.turn_ttft` is a
   different, turn-level number measured from the turn's start, and is not
   that latency). Codex states no
   cost at all, so none is reported rather than derived. What a vendor states
   once and then omits is remembered: Claude Code threads a conversation
   server-side, and a continuation states neither the system prompt nor the
   tool catalogue, so both are carried forward from the call that opened the
   thread — reporting the continuation without them reads as the prompt having
   been cleared mid-turn. Reasoning the vendor withheld is reported as
   withheld, never dropped: Claude Code redacts thinking in both the body log
   and the SDK stream while its token count survives, and a dropped block made
   a turn that reasoned look like one that did not. Hosts record trajectories with
   `HarnessTrajectoryRecorder`, never by reading vendor data. The recorder
   marks the user messages carrying a turn's host inputs as the external
   user's and remembers those message ids: whose a message is does not change
   when its turn ends, and restating it as the harness's own would replace it
   in the next window and read as the same message twice. Provenance follows
   delivery, not wording: everything a host sends through the protocol is the
   user's, and the messages a harness adds to its own context along the way
   (CLI reminders, environment notes, tool-availability notices) match no
   input and stay its own.
   Provenance and conversation message ids both survive a member restart: the
   recorder recovers the ids it had recognized from the subject's committed
   window, and a provider derives a conversation message's id from the message
   alone, never from what the observer happens to have seen.
6. **User input is an interaction.** Claude `AskUserQuestion`, Codex
   `request_user_input` (App Server request `item/tool/requestUserInput`,
   parsed from the raw `_approval_handler` params because the SDK has no
   generated type for it) and DeepAgent `ask_user` interrupts become
   `UserInputRequest`s; the turn stays open until the host answers. When the
   host declares USER_INPUT / TOOL_APPROVAL the Claude harness switches
   `permission_mode` to `default` so the SDK actually consults `can_use_tool`;
   the Codex harness adds `features.default_mode_request_user_input=true`
   because the tool is off in the CLI's default mode.
   The native DeepAgent harness maps interrupts by `interrupt_kind`
   (`request_id` = interrupt id; `provider_data` carries `kind`,
   `interrupt_id`, `tool_call_id`): approval kinds become
   `ToolApprovalRequest` under TOOL_APPROVAL when the card lists it (ABORT /
   `interrupt=True` stop the turn, `updated_arguments` denies the call,
   ALLOW_FOR_SESSION with `provider_data.persist_allow=True` allows
   permanently), else a `UserInputRequest` with allow / allow_always / deny
   choices translated by `interrupt_answer` (no word denies); `client_tool`
   becomes `DynamicToolCallRequest` under DYNAMIC_TOOL_CALL, else the call
   ends with a tool error, and client calls are asked last; other kinds,
   undeclared ones included, get the content as is. A workflow interaction
   is no interrupt request: its `request_id` is its own id (`interrupt_id`
   and `kind` empty) and it is answered by that id. As before, every host
   with an interaction handler is asked approvals and questions, whatever it
   declared.
   An auto-approving `HarnessIOAdapter` still surfaces approvals that carry
   an `interrupt_id`, and matches `update(tool_call_id)` answers to them.
7. **The IO adapter is the only DeepAgent-facing projection.** `HarnessIOAdapter`
   emits `llm_output` / `llm_reasoning` / `tool_call` / `tool_result` /
   `llm_stream_restart` / `__interaction__` chunks (plus, on request, a failed turn's `task_failed`
   frame and a finished turn's `answer` chunk carrying the reply segment after its last tool call, or `final_output`
   only when the turn streamed no answer text at all) and resolves `InteractiveInput` against pending
   interactions; `agent_teams.external.member_runtime` composes it instead of
   projecting events itself. A `tool_result` chunk keeps the structured `result`
   and adds `rendered_result` (the text the model read) as a separate field when
   the provider supplies it; DeepAgent's `_ObservationRail` carries it through
   `ItemLifecycleEvent.data` and the tool-result `ContentBlock.data`.
8. **The authentication fallback runs in the skeleton and is ratified before
   it commits.** Providers declaring `AUTH_FALLBACK` implement only
   `_auth_fallback_payload`, `_reconnect_for_auth(fallback=)` and
   `_on_auth_endpoint_changed(fallback=)`; `SerializedTurnHarness` reacts to an
   `auth_required` turn failure (once per turn, one activation per cycle) by
   reconnecting the same session on the fallback, then sending a
   `ProviderInteractionRequest(request_type=AUTH_FALLBACK_REQUEST_TYPE)` through
   `_confirm_provider_extension`, and replays the turn. A host without
   `PROVIDER_INTERACTION` implicitly agrees; a host that declines makes the
   harness reconnect the primary model (same session / thread) and fail the
   turn with the original `auth_required` error. A ratification that raises
   or answers out of protocol counts as a decline, and nothing in the fallback
   flow may escape the supervisor: the turn always ends. A provider whose
   restart can fail keeps the session id and restores it on the next turn,
   on the model selected at runtime. Never loop on the fallback inside a
   provider's own turn code. If reconnecting the original
   endpoint fails, the next accepted input attempts one reconnect before
   dispatch. Keep the same session/thread; never replay the failed input or
   silently use the declined fallback. `HarnessIOAdapter` only
   declares `PROVIDER_INTERACTION` when a `provider_interaction_handler` is
   bound; `agent_teams.external.member_runtime` binds one that answers
   `auth_fallback` from the team DB promotion.
9. **The manifest is DeepAgent-first.** `create_harness` hot-loads the full
   `AgentTemplateSpec` for `native`; third-party providers only take the model
   endpoint and, through `build_harness_context`, the rendered prompt sections
   and MCP servers. Portable `skills` are copied before SDK startup into the
   CLI project discovery directory: .claude/skills, .agents/skills, .dsh/skills.
   `skill_conflict` defaults to skip; replace stages a complete bundle before
   renaming the existing directory. Never remove copied skills at stop.
   Manifests carrying `tools` / `rails` / `subagents` are still rejected.
   Every provider that runs a model implements
   `ModelConfigProvider.model_config(ModelChoice, *, fallback=None)`; the
   manifest factory and the team spawn path both call it through
   `factory.provider_model_config`, which refuses a provider without the hook
   and an endpoint choice on a card without `ENDPOINT_MODELS`. Claude Code /
   Codex / DSH implement it; no host code branches on a provider name to set a
   model. Third-party providers pass their own skill directory to
   `install_skills(..., scan_dir=...)`.
10. **Model control is base-class owned.** `SerializedTurnHarness` implements
    `HarnessModelControl`: `list_models` / `set_model` gate on the card,
    `set_model` applies under `_command_lock` while idle and otherwise merges
    into a pending selection that the supervisor applies after STARTED and
    before `_execute_turn` (failure → WARNING `DiagnosticEvent`, turn keeps
    running). Providers only implement `_list_models` / `_apply_model_selection`
    and must keep the selection across reconnects: Claude Code / Codex fold it
    into `_active_model` and `_primary_model` (the endpoint a declined auth
    fallback returns to). Claude switches with `set_model()` and hot-applies
    effort through the private `apply_flag_settings` control request
    (`apply_claude_flag_settings`, reconnect when the SDK lacks it); Codex
    passes `model=` / `effort=` on the next `thread.turn()` only, because the
    App Server keeps turn overrides sticky. Both announce
    `ProviderEvent("session/model_changed", {model, effort})`. A Codex model
    without `provider` / `api_base` stays on the official endpoint and keeps
    the approval reviewer; only `CodexModelConfig.is_external` bypasses it.
11. **A turn ends when every message it submitted has been answered.** A
    steered message the vendor folds into the running cycle and one it answers
    in a cycle of its own belong to the same turn; ending at the first terminal
    the SDK reports drops the second cycle's output into the next turn. Claude
    Code reads the CLI's `command_lifecycle` receipts for this, one layer below
    the SDK parser that drops them: `claudecode/lifecycle.py` wraps the
    transport, keys receipts by the `uuid` each submitted message carried, and
    appends a synthetic `system` frame once none is outstanding, which the turn
    loop consumes as the end of the turn. A CLI build that reports no receipts
    degrades to the first result; an interrupted or failed cycle settles at
    once, because its receipts never arrive; a message left unacknowledged for
    `lifecycle_ack_timeout_s` after a result is dropped with a WARNING
    `DiagnosticEvent`. A turn spanning several cycles sums the per-cycle usage
    and reports cost as what it added to the session total, which is what the
    CLI counts.
12. **A provider states how its CLI names the tools the host registered.** A
    host writes its prompt in terms of the tools it registered, by the names it
    gave them; a CLI shows them under a namespace of its own and may ship a
    built-in whose name resembles one of them, so a bare name has two readings
    and a smaller model picks the wrong one (a Claude Code member answered
    `send_message` with the CLI's own `SendMessage`). Before the host prompt,
    each provider leads with the `<mcp-tools>` declaration built by
    `mcp_naming.mcp_tool_naming_preamble`, one line per registered server
    carrying the name pattern that server's tools are addressed by: Claude Code
    `mcp__<server>__<tool>`, Codex `mcp__<server with - as _>.<tool>`. The
    pattern is the provider's alone — the host only says which server its bare
    names belong to, and the two meet on the server name, so neither has to
    know the other's rule and a provider that declares nothing still leaves the
    host's statement true. Codex builds the pattern from the same
    `namespaced_tool_name` its observer reads a call back with, so the name the
    model is told and the name the trajectory records cannot drift apart.
    Built-in tools are never removed to resolve the clash: a CLI's own
    subagents and messaging are its business, and the team's teammates are a
    layer above them.
13. **Model stream items follow the host's capability.** `native` and
    `native_v2` list `MODEL_STREAM_OBSERVATION`; when the host declares it they
    switch on the agent's `stream_model_events` (`native_v2` after
    `agent.start`, which may rebuild the inner ReAct agent) and
    `native/model_stream.py` turns each `llm_stream_event` frame back into a
    `ModelStreamEvent` and then into item events. Only a model in Responses
    mode writes these frames: with Chat Completions or another API the host
    gets no model items, and no warning. Function-call arguments go
    out as `UPDATED {"arguments_delta"}` once a batch holds 1 KB or its first
    delta is 200 ms old; the item's `COMPLETED` carries the whole arguments,
    `call_id` and `name`. Every opened item is completed: by its own done
    update, by the closing update (`interrupted` with the reason, `failed`,
    `cancelled`), by a restart, before `native_v2` enters `PAUSED`, or at the
    turn's end. The paused checkpoint retains the ids already taken. Envelope
    item ids stay unique among all the turn's items: a provider id that an earlier model
    item or a tool item uses, or that equals the item's own call id (its tool
    item takes that), gets `#n`, and `data["provider_item_id"]` keeps the
    provider's id. Without the capability the frames are
    dropped, even when the agent owner turned the option on. The agent's
    `llm_stream_restart` frame (S_04 invariant 22) reaches every host as the
    provider event it was, and `AnswerStart` drops the partial answer from the
    turn result;
    with the capability the harness first closes the open items and restates
    the kept text with a SNAPSHOT. The harness never sets
    `interrupt_stream_on_steer`: whether a steer stops an answer stays the
    agent owner's choice, and a stopped answer's closing update closes its
    items like any other. `HarnessIOAdapter` projects the restart event back
    to an `llm_stream_restart` chunk and leaves the dropped text out of the
    turn's `answer` chunk. After a restart, the adapter uses the terminal
    assistant text from the last known tool boundary. Native consumes final
    answer frames and tool-only deltas that the adapter may never see. When
    the offset is unknown (a cold resume or a tool after a restart), the
    adapter keeps only the segment it observed after the last tool.

## Change requirements

- Third-party providers are separate pip packages generated with the
  `harness-provider-integration` skill; they may only depend on `harness_protocol`
  and on `base` / `jsonsafe` / `inputs` / `mcp_naming` / `skills` / the factory
  registration API here. Treat those as public: changing them breaks installed
  provider packages.
- New built-in provider: subclass `SerializedTurnHarness`, add a `*HarnessProvider`,
  register the name in `factory.resolve_provider` / `PROVIDER_NAMES`, add
  fake-SDK unit tests under `tests/unit_tests/harness_providers/` and a real
  CLI suite under `tests/system_tests/harness_providers/` reusing
  `_contract.py`.
- Mapping changes need the corresponding fake-SDK test updated; keep raw SDK
  objects out of `ProviderEvent` payloads (`to_json_safe` first).
- Public protocol changes are made in `openjiuwen/harness_protocol` first.
- **Settle a question about vendor data from the vendor's own record.** What a
  provider emits has already been through its mapping, so reading a
  `ModelRequestEvent`, a `gen_ai.*` attribute or a recorded trajectory back
  confirms that mapping and nothing else — a field the mapping drops looks
  exactly like a field the vendor never sent. Go to the source the vendor
  writes: Claude's raw request/response bodies, Codex's rollout payloads and
  `~/.codex/sessions`. Tool naming was decided twice from the projected form
  before the rollout showed that a Codex call also states the namespace its
  tool is in, which the projection had dropped.
- A fake SDK is only evidence about our code. Shape its fixtures like records
  taken from a real run, or a test will pin a payload the vendor never sends.
