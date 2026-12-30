---
id: F_20261229_1205_responses-four-abilities
title: "Responses phase 3: reasoning back, tools mid-task, tool images and files, stream updates"
type: F
author: AlbertYulius
date: 2026-12-29
designs:
  - D-20261127-1102-responses-native-support
modules:
  - llm
  - tooling
  - mcp
  - single-agent
  - context-engine
  - session
  - observability
  - harness
  - browser-automation
files:
  - openjiuwen/core/common/exception/codes.py
  - openjiuwen/core/context_engine/token/base.py
  - openjiuwen/core/context_engine/token/native_tokenizer_counter.py
  - openjiuwen/core/context_engine/token/string_length_counter.py
  - openjiuwen/core/context_engine/token/tiktoken_counter.py
  - openjiuwen/core/context_engine/token/tiktoken_model_counter.py
  - openjiuwen/core/foundation/llm/__init__.py
  - openjiuwen/core/foundation/llm/model.py
  - openjiuwen/core/foundation/llm/model_clients/__init__.py
  - openjiuwen/core/foundation/llm/model_clients/openai_account_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/openai_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/responses_model_client.py
  - openjiuwen/core/foundation/llm/schema/__init__.py
  - openjiuwen/core/foundation/llm/schema/config.py
  - openjiuwen/core/foundation/llm/schema/message.py
  - openjiuwen/core/foundation/llm/schema/message_chunk.py
  - openjiuwen/core/foundation/llm/schema/stream_event.py
  - openjiuwen/core/foundation/llm/utils/bounded_cache.py
  - openjiuwen/core/foundation/llm/utils/endpoint_profiles.py
  - openjiuwen/core/foundation/llm/utils/image_fit.py
  - openjiuwen/core/foundation/llm/utils/message_attachments.py
  - openjiuwen/core/foundation/llm/utils/request_parameter_fallback.py
  - openjiuwen/core/foundation/llm/utils/request_sanitizer.py
  - openjiuwen/core/foundation/llm/utils/responses_items.py
  - openjiuwen/core/foundation/llm/utils/responses_plan.py
  - openjiuwen/core/foundation/llm/utils/responses_tool_images.py
  - openjiuwen/core/foundation/llm/utils/responses_transport.py
  - openjiuwen/core/foundation/llm/utils/responses_utils.py
  - openjiuwen/core/foundation/llm/utils/stream_closing.py
  - openjiuwen/core/foundation/tool/__init__.py
  - openjiuwen/core/foundation/tool/attachments.py
  - openjiuwen/core/foundation/tool/base.py
  - openjiuwen/core/foundation/tool/client.py
  - openjiuwen/core/foundation/tool/file_text.py
  - openjiuwen/core/foundation/tool/mcp/base.py
  - openjiuwen/core/foundation/tool/mcp/client/playwright_client.py
  - openjiuwen/core/foundation/tool/mcp/client/sse_client.py
  - openjiuwen/core/foundation/tool/mcp/client/stdio_client.py
  - openjiuwen/core/foundation/tool/mcp/client/streamable_http_client.py
  - openjiuwen/core/foundation/tool/pdf_text.py
  - openjiuwen/core/session/tracer/decorator.py
  - openjiuwen/core/single_agent/ability_manager.py
  - openjiuwen/core/single_agent/agents/react_agent.py
  - openjiuwen/extensions/observability/callback_handler.py
  - openjiuwen/harness/image_modality_probe.py
  - openjiuwen/harness/rails/multimodal_context_summarizer_rail.py
  - openjiuwen/harness/subagents/browser_agent.py
  - openjiuwen/harness/tools/browser_move/clients/result_content.py
  - openjiuwen/harness/tools/browser_move/clients/stdio_client.py
  - openjiuwen/harness/tools/browser_move/clients/streamable_http_client.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/agents.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/browser_working_context.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/config.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/runtime_tools.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/service.py
  - openjiuwen/harness/tools/filesystem.py
  - pyproject.toml
  - tests/unit_tests/agent/react_agent/test_multimodal_tool_results.py
  - tests/unit_tests/agent/react_agent/test_react_agent_api_modes.py
  - tests/unit_tests/agent/react_agent/test_react_agent_iteration_limit.py
  - tests/unit_tests/agent/react_agent/test_react_agent_session_header.py
  - tests/unit_tests/core/context_engine/test_saved_reasoning_tokens.py
  - tests/unit_tests/core/foundation/llm/saved_requests/api_key_responses_tool_round_trip.json
  - tests/unit_tests/core/foundation/llm/saved_requests/chatgpt_login_reasoning_and_limits.json
  - tests/unit_tests/core/foundation/llm/saved_requests/chatgpt_login_tool_round_trip.json
  - tests/unit_tests/core/foundation/llm/test_model_stream_timeout.py
  - tests/unit_tests/core/foundation/llm/test_reasoning_resolver.py
  - tests/unit_tests/core/foundation/llm/test_responses_diagnostics.py
  - tests/unit_tests/core/foundation/llm/test_responses_files_audio_video.py
  - tests/unit_tests/core/foundation/llm/test_responses_image_fit.py
  - tests/unit_tests/core/foundation/llm/test_responses_native_input.py
  - tests/unit_tests/core/foundation/llm/test_responses_reasoning_plan.py
  - tests/unit_tests/core/foundation/llm/test_responses_reasoning_replay.py
  - tests/unit_tests/core/foundation/llm/test_responses_reply_items.py
  - tests/unit_tests/core/foundation/llm/test_responses_request_plan.py
  - tests/unit_tests/core/foundation/llm/test_responses_stream_events.py
  - tests/unit_tests/core/foundation/llm/test_responses_tool_images.py
  - tests/unit_tests/core/foundation/tool/test_streamable_http_client.py
  - tests/unit_tests/core/foundation/tool/test_tool_attachments.py
  - tests/unit_tests/core/foundation/tool/test_tool_render_for_llm.py
  - tests/unit_tests/core/session/tracer/test_decorator.py
  - tests/unit_tests/core/single_agent/test_client_tools.py
  - tests/unit_tests/extensions/observability/test_callback_handler.py
  - tests/unit_tests/fixtures/fake_llm_servers.py
  - tests/unit_tests/fixtures/slow_pdf_text.py
  - tests/unit_tests/fixtures/tiny_office.py
  - tests/unit_tests/fixtures/tiny_pdf.py
  - tests/unit_tests/harness/rails/test_multimodal_context_summarizer_rail.py
  - tests/unit_tests/harness/test_deep_agent_terminal_stream.py
  - tests/unit_tests/harness/test_image_modality_probe.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_runtime_rail.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_runtime_tools.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_worker_allowlist.py
  - tests/unit_tests/harness/tools/browser_move/test_config.py
  - tests/unit_tests/harness/tools/browser_move/test_create_browser_agent.py
  - tests/unit_tests/harness/tools/browser_move/test_service.py
  - uv.lock
---

# Responses phase 3: reasoning back, tools mid-task, tool images and files, stream updates

## Basis

- [Design D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) covers the four abilities in section 6.1 of the roadmap for #2898.
  - section 5.4 (F2, D-08) for sending reasoning back;
  - section 5.5 (F3, D-09) for tools added mid-task;
  - section 5.6 (F4, D-10) for browser screenshots, tool images, PDFs, audio and video;
  - section 5.7 (F5, D-12), the typed-updates part, for stream updates;
  - section 5.9 for the provider facts behind the rules rows.
- The session-header fix is not in the roadmap; see the deviations.
- The browser screenshot fix updated harness specs S_04, S_05 and S_18. The later changes to tool attachments and the summarizer are described here and in the API guides.
- Recorded on 29 December 2026. The session header, reasoning, stream updates, browser screenshots and tool images have landed on develop. This change adds files, audio and video.
- The mid-task tool announcement work remains on its own branch. Its decisions and evidence below describe that branch. The files listed above cover the implementation in this tree. The announcement planner and its tests belong to the separate change.

## Decision ownership

This record continues [phase 2](F_20261217_0952_responses-native-support_responses-shared-building-blocks.md). It covers subsequent decisions and where implementation differs from the design.

It closes the two phase 2 leftovers handed to the reasoning change:

- **Saved items are matched to tool calls by `call_id`.** Done: a reply's saved reasoning goes before the tool call with the same `call_id`. A saved call that the message no longer has (an extension replaced it) drops its reasoning.
- **Sealed reasoning is kept out of trace bodies.** Done for `encrypted_content`, which recorded request bodies cut down to its length.

The [browser screenshot record](../bugfix/harness/B_20261127_1146_browser-screenshots-reach-model.md) explains the original symptom and its causes.

## What was built

1. **Earlier reasoning goes back at every step.**
   - Each earlier reply's saved reasoning items go back in the request, each just before the first text or tool call that followed it in the reply. Text and tool calls still come from the message.
   - The rules row gives the shape (`reasoning_replay`):
     - `sealed` (OpenAI, ChatGPT login) sends the saved item to its original provider, host and model. Elsewhere it uses an assistant message beginning with `[Earlier reasoning]` if readable text exists.
     - `sealed_or_own_text` (OpenRouter) also allows a model's own readable reasoning to return as a reasoning item.
     - `sealed_or_text` (DashScope, SGLang): the same, with a readable reasoning item as the fallback;
     - `text` (DeepSeek, Zhipu, Moonshot, vLLM): always a readable reasoning item, never `encrypted_content`;
     - `none` (unknown servers): nothing, as before.
   - Dropped with a debug log: reasoning whose call or text the message no longer has, reasoning that led to nothing, an unknown saved version, and reasoning with no readable text where its sealed copy can't go.
   - A reasoning request (effort not `"none"`) to the OpenAI, ChatGPT-login or OpenRouter row asks for `summary: "auto"` and `include: ["reasoning.encrypted_content"]`, unless the call set them. On OpenAI's own host, models named in the row (`gpt-5.6`, `gpt-6.1-sol`) also get `context: "all_turns"`.
   - If the server rejects a summary the client added, it retries without that option. If the server refuses an encrypted item, the client retries with readable text. It remembers successful fallbacks.
   - A replayed tool call's item id goes out only when it is real (starts with `fc_`).
   - Trace frames get the request body with each `encrypted_content` cut to its length.
   - All four token counters add the saved reasoning text, plus the reply's `reasoning_tokens` when an item holds only a sealed copy. Messages without saved items count as before, so Chat-mode counts don't change.
   - `extensions.responses.reasoning_replay` defaults to `"auto"`. Set it to `"off"` to disable replay.
2. **Tools added mid-task are announced in place on the separate tools branch.**
   - Where the rules row allows it (`announces_tools`: OpenAI's own host, the ChatGPT login, Moonshot), the top-level tool list stays as first sent. A new tool goes in an `additional_tools` input item at the end of the input. Earlier announcements are sent again in place, before the reply that followed them.
   - A planner (`llm/utils/responses_tool_layout.py`) works this out from a note saved with each reply (`responses_items["tool_layout"]`: the top-level names, the names announced, the count and a digest of every definition sent).
   - The planner restores the full list and logs the reason if a name is ambiguous, the origin or a definition changes, a tool or announcement disappears, a note is missing or damaged, or a new tool is not a function. A built-in tool is keyed by type and a hash of its definition. The log names a changed one by type and label, such as `mcp (github)`, and a removed one by type.
   - When an endpoint refuses `additional_tools`, the client sends the tools at the top once and remembers the choice for that model only if the retry succeeds.
   - Off switch: `extensions.responses.announce_tools: "off"` (default `"auto"`). DeepSeek, OpenRouter, DashScope, Zhipu, vLLM, SGLang and unknown servers keep the whole list.
3. **Browser screenshots reach vision models.** In both modes. Only a successful capture by the browser's own screenshot tool, whose receipt says it ran, counts as task evidence, and the evidence names the tab open at the capture. See its B record.
4. **Tools hand images to the model.**
   - `make_tool_image` and `tool_output_with_attachments` in `openjiuwen.core.foundation.tool`, and a new error code `TOOL_ATTACHMENT_INVALID` (182013). MCP and client-tool images go through `make_tool_image`.
   - ReActAgent records which call made each tool image, in the picture message's metadata, and keeps it through an approval pause.
   - At request time, where the row allows it (`tool_result_images`: OpenAI, ChatGPT login, OpenRouter, DeepSeek, Moonshot, DashScope, MiniMax), each image moves into its call's `function_call_output`, with its label. An image whose call isn't in the request stays in the user message. Option: `extensions.responses.tool_image_placement` (`"auto"`, `"inside"`, `"separate"`).
   - Tool images are fitted to the row's `image_limits` (`llm/utils/image_fit.py`, Pillow): converted to PNG when the format isn't taken, resized, re-encoded, or replaced by a note (`[Image not sent: <reason>.]`) when unreadable or far too large.
   - When an endpoint refuses a list output, the client retries with the images, files or videos in a user message. A label moves only when its prefix matches the media type. Unlabelled media leave the tool text in place.
   - The image-support probe's cache key includes the mode.
   - Core requires Pillow 9.3.0 or later. Browser screenshots carry their call IDs too. When older screenshots are archived, the replacement note points to the latest screenshot.
5. **Tool and user attachments follow the provider's input rules.**
   - `make_tool_attachment` accepts bytes, base64 or a data URL. The tool and `ReadFileTool` share PDF, Word and Excel readers. Tool text and code can also supply fallback text.
   - ReActAgent keeps text or a note in the tool message and retains attachment data in metadata where the provider can use it. MCP audio, binary resources and client tool blocks follow the same path. Iteration observations, model call logs, Responses `LLM_INPUT` callbacks and trace metadata omit the stored data.
   - OpenAI and the ChatGPT login accept the configured file types inside the call result. OpenRouter gets PDFs there. MiniMax gets supported videos there. Other tool media use a labelled user message after the group of results where supported.
   - User files go to OpenAI, the ChatGPT login, OpenRouter and GLM (a data URL without a filename). Audio goes to OpenRouter, `gpt-6.3-astra` on the OpenAI and login routes and `qwen3.8-omni-flash` on DashScope. Video goes to MiniMax, OpenRouter and the same Qwen model (links only). Kimi image links become notes.
   - The summarizer counts file, audio and video turns by model step. Parallel outputs share a step. The newest unseen step is protected. With `tool_images_only=True`, only tool messages count for this trim and user media stay in context.

6. **Typed stream updates for callers that ask.**
   - `ModelStreamEvent` and `ModelStreamEventKind` (`llm/schema/stream_event.py`), exported from `openjiuwen.core.foundation.llm` and its `schema`.
   - `Model.stream(..., stream_events=True)` asks for them. They ride on chunks, in `AssistantMessageChunk.stream_events`; a chunk may carry updates only.
   - Order per stream: `response_started`; per item, `item_started`, its deltas and `item_done`; then exactly one of `response_done`, `response_failed` or `stream_interrupted`. Provider events may come anywhere in between.
   - A broken or failed stream reports the failure, yields its closing update, then raises as before.
   - The option never reaches a request body. With it off, output is unchanged.
7. **Agent runs send their session id.** In Responses mode, ReActAgent passes the session id on each model call of its loop, streamed or not. The client sends it as a header where it already sends session headers (OpenAI's hosts and the ChatGPT backend). New `uses_responses_api(config)` in `model_clients`.

## Development decisions

The reasoning change:

- **Reasoning placement uses the original text.** `has_text` is evaluated before cleaning. This keeps reasoning before a tool call when blank text disappears and prevents a generated empty-turn note from claiming reasoning. The fallback uses `any` for enabled options and separate checks for refused fields and readable reasoning, preserving retry priority without assignment expressions.
- **Each reply's reasoning is matched only within that reply,** so call ids that repeat across replies (Kimi's `get_weather:0`) never cross.
- **The host in the origin includes the port,** as saved. A plan without an origin sends nothing sealed.
- **"Sealed" counts `signature` too,** for OpenRouter's non-OpenAI reasoning items.
- **The readable fallback starts with `[Earlier reasoning]`,** a plain prefix rather than XML-like tags, so the model has less markup to copy.
- **A refused summary is retried.** OpenAI refuses `reasoning.summary` until the organisation is verified. Without a retry, a direct API-key user of an unverified organisation would get a 400 where the request used to work.
- **The asks sit in the shared request builder,** so both clients follow them. The ChatGPT login's default `{effort: "medium", summary: "auto"}` is unchanged.
- **The off switch removes everything the feature adds:** no reasoning back, no asks, no ChatGPT summary change. It does not cover the item-id fix, the trace cut or the summary retry, which act only on a bug, a trace or a refusal.

The tools-mid-task change:

- **The note lives inside the saved items,** which stay version 1. The Chat strip, the log scrub and the trace summary already cover it.
- **The note records the planned layout, not the accepted one.** The client works it out from the body before the refusal retry. After a refusal, that model's requests are built the same way every time, so they still share their start. The transport only carries the note.
- **Notes only where the plan announces.** Other rows and `announce_tools: "off"` save none, so their saved items are unchanged.
- **The note keeps a count beside the digest,** to tell a dropped announcement from a changed definition in the log, and to find where a layout started (a request that announced nothing).
- **A request without tools saves no note.** So a tool-less first round followed by a tool sends the whole list once. Keeping an empty top-level list would push every later tool into items after any tool-less call, such as a summary.
- **Cutting only the last reply is no reset:** its tools are announced again at the end. Cutting an earlier announcing reply resets.
- **Refusal detection** excludes 401, 403, 408 and 429. A list of accepted types that mentions `additional_tools` does not indicate refusal. The planner counts message positions through cleaning and exempts the announcement from empty-message repair. The `_note` check uses `all` to validate the same fields.
- **Origin is computed by one function,** `request_origin()`, for both the plan and the saved reply, since the planner compares them.

Not chosen:

- Codex-style tool updates instead of a reset.
- A "tools changed" hint text for the model.

The tool-images change:

- **Images move when the request is built; the stored history keeps the old layout** (tool message, then a picture message). The summarizer rail, Chat mode and sessions saved before keep working; only a metadata key is added.
- **Call ids are kept per content index** in the picture message, since one picture message holds images from several calls. Messages without the key stay separate.
- **Only tool images are fitted, in both layouts, on rows with limits.** User-message images and Chat stay as they are, so no saved copy moved.
- **Image fitting runs in a worker.** It respects EXIF orientation and caps the longer side at 1,750 pixels on OpenAI and the ChatGPT login. Images over ten times a byte limit or over 89,478,485 pixels become notes, as do decompression bombs. Decoding a picture just below the pixel limit can still add about 720 MB.
- **A locked cache** holds at most 128 fits and 64 Mi characters. The files change reuses the bounded cache implementation for PDF text. The retry gate includes the image and media options in the existing `any` check.

- **DeepSeek's 32 MiB limit is on the data URL's length,** not the decoded bytes: its guide counts the encoded string.
- **The layout retry** uses the shared refusal handler in both clients. The error must identify the tool output and a shape such as string, array or list. This prevents a failure in an unrelated string field from changing later requests.
- **The probe key includes the mode** because image support can differ between Chat and Responses for one model and endpoint.

The files change:

- **Fallback text stays in history.** If a processor replaces that text the builder respects the edit. Switching providers cannot restore bytes discarded on an earlier turn. Chat reads the tool text or note and keeps its existing user-message behavior.
- **Document parsing runs off the event loop.** The four MCP clients retain their existing call timeouts. The default client completion and output conversion run in a worker. Custom completion keeps its original calling convention. The Office readers consume the size-checked bytes supplied by the filesystem backend.
- **Request budgets include earlier turns.** `convert_messages` passes the plan through `within_request_limits` to `_convert_message_list`. When a total exceeds the limit, the second pass keeps newer parts first. The OpenAI routes use a combined 50 MB file limit. MiniMax gets up to 20 videos and 96 MB of video data URLs. Links and IDs have no local bytes to measure.
- **Retry refusals at request opening.** An unsupported audio or video error replaces the affected tool clips with notes. An `audio_too_large` error uses over-limit notes for tool audio. The client remembers a successful fallback by model and kind, or by model and clip for size refusals. Cleaned messages retain the clip records needed for retry. User media are never removed by this retry.
- **Malformed or empty attachments** become notes when the agent cannot read them. For user files, the builder removes whitespace before checking for data. Without bytes it sends a file ID or URL if available, otherwise an empty-file note. The helper rejects invalid base64. Missing optional readers leave no extracted text.

- **A broken MCP blob becomes a note,** not an exception, so one bad resource doesn't fail the whole tool result.
- **Moonshot image links are not fetched:** the request builder makes no network calls.

The stream-updates change:

- **Each update carries the item's whole identity** (id, type, output index, call id, name, tool-call index once known). `response_failed` also carries the open item ids and a status (`failed` or `cancelled`).
- **Updates follow the reader's chunks.** An update goes to the item the reader put the event's output in. Text that a done event adds comes as one last delta, so the joined deltas always equal the merged chunks.
- **The failure is reported before its update reaches the caller,** so a reader that stops at the update still has the failure reported. The transport hands the closing update on the error, and the client reports the failure (error callback and log) before yielding it.
- **The option reaches a client's internals only when a caller asks,** so an override or custom transport written before it existed keeps working while it is off. With it on, such an override fails with a wrapped `TypeError`.
- **Support is checked before the KV-cache lease is taken,** so a failing check leaves no lease open.
- **A client that can't give updates warns once per `Model`,** and the option goes nowhere.
- **Updates carry the provider's output as received.** A transform that changes a chunk's text must change or drop the matching deltas; the docs say so.
- **Stream fixtures** are built directly in the stream tests. They check chunk and reply behavior with updates off.

The session-header fix:

- **The id is the session's cache identity,** else the context's session id. That is the runtime id, except for team members (their own id) and an explicit affinity id.
- **DeepAgent's inner agent sends DeepAgent's id; subagents send their own.** With no session, the agent's automatic session id goes out; a shared `default_session` only lowers hit rates.
- **Ids that can't be headers go as a hash.** The id is stripped; a blank one sends nothing; printable ASCII up to 256 characters goes as it is; anything else goes as `sha256-` and the first 32 hex digits of its hash.
- **Only Responses models get it,** decided from the config, because a Chat client in affinity mode turns `session_id` into `agent_hint`.
- **Only the agent loop's model call sends it.** Rails' own model calls don't. Compressors and the session-memory updater, which run their own agent, send their throwaway session's id.
- **The clients are untouched:** they already send session headers only to OpenAI's hosts and the ChatGPT backend.

## Deviations from the design

- **The session-header fix is not in the roadmap.** It fixes a bug: agent runs in Responses mode sent no session id, so the ChatGPT backend's prompt cache missed. The separate tools branch builds on it.
- **The reasoning change:**
  - Five replay formats cover the provider differences in section 5.2. OpenRouter distinguishes a model’s own readable reasoning from a different model’s summary. DashScope and SGLang allow a readable reasoning item as a fallback.
  - Reasoning that led to a text answer also goes back, before the text. Section 5.4 places reasoning only before its tool call; D-08 says every earlier turn, and OpenAI's `all_turns` uses it.
  - A refused summary is retried without it. Section 9.1 expected the request to work, with only the fallback after a model switch losing its text.
  - After a model switch, DeepSeek and GLM get the readable text from the saved items, not from `reasoning_content` as the 5.4 table says. A history without saved items (from Chat mode, or built by hand) gets no reasoning back, as section 5.8 says for such turns.
  - Three saved request copies changed on purpose, two of them ChatGPT-login copies, which section 7 does not list. The API-key and ChatGPT-login tool round trips lose a made-up item id (`call_1`). The ChatGPT-login reasoning copy gains `summary: "auto"`, because an explicit effort now asks for the summary there too.
- **The tools-mid-task change:** a refused announcement has a retry. Section 5.8 lists no fallback for it.
- **The tool-images change:**
  - The DeepSeek row puts tool images inside for every DeepSeek model; section 5.6 names only its flash model.
  - MiniMax takes tool images inside the result, with a 10,000,000-byte limit and a maximum aspect ratio of 200 to 1.
  - Moonshot's base64-only rule (`images_need_data_url`) came with the files change, not this one. An image link in a user message becomes a note.
  - Client-tool image items gain a `mime_type` key; section 5.6 asked for identical output. MCP output is identical, and the agent ignores the key.
  - Retried media retain their own labels and do not acquire a shared heading.
  - Only tool images that carry their call id are fitted or moved; D-10 asks for every image to be checked. Pictures from other producers (`read_file`, computer use, reward checks) and sessions saved before stay separate and unfitted.
- **File and media rules extend sections 5.6 and 5.9.** OpenAI accepts more tool file types than PDF. OpenRouter stays PDF-only for tool output because other files disappeared on one route. MiniMax supports video inside tool results. Audio goes in a following user message because some providers silently discarded it inside tool results. The model-specific audio and video rules above replace the older table. Unsupported user files now become text or notes. Section 5.8 did not include the media retries.
- **The stream-updates change:** section 5.7 leaves update-only chunks out of timing, chunk counts and the session tracer. They are also left out of `Model.stream`'s completed message and the trace export.
- **New public names not in the design's tables,** all additive:
  - on the rules row, `all_turns_models`, `ImageLimits`, `AttachmentLimits`, native file types, video formats and the nested, flat and URL audio formats,
  - on the request plan: `origin`, `request_origin()` and the `announces_tools` property;
  - in the saved items: the `tool_layout` key;
  - `AssistantMessageChunk.stream_events` and `carries_only_stream_events()`, and a `stream_update` attribute on a stream error;
  - `ModelStreamEvent` and `ModelStreamEventKind` also exported from `openjiuwen.core.foundation.llm`;
  - `uses_responses_api()` in `openjiuwen.core.foundation.llm.model_clients`.

## Evidence

| Date / scope | Version and environment | Command or record | Result | Gaps |
| --- | --- | --- | --- | --- |
| 30 Dec, attachment review fixes | PR #4666 on `d1bfe4b0`, Linux, Python 3.12.16, PR modules over openjiuwen 0.1.23.post1 | pytest on Responses, tool attachments, callbacks, message origin and session tracing | All 25 new cases reproduced the issues before the fix. All 1,323 cases passed after it. The model received the PDF while callback and context-window metadata omitted it. | Local fixtures only |
| 17 Dec, reasoning | Windows, Python 3.11 | Request and replay tests, including empty text | 201 cases in 43 functions. With only import shims on the earlier code, 154 failed and 47 served as guards. | Local tests |
| 17 Dec, reasoning live | OpenRouter, DeepSeek and ChatGPT login | Tool loops, second turns and a model switch | 71 requests, 70 successful and one deliberate refusal. The fallback sent readable reasoning and retained the order of blank-text turns. | No direct OpenAI API key |
| 2026-12-04 and 2026-12-08, session header: the ReAct, LLM, single-agent and KV-cache tests; whole folders | the session-header fix; Windows 11, Python 3.11, fake model servers | pytest on those folders; then, on the final fix, on `agent`, `core` and `harness` (without the personal-context worker tests and one test that can hang) | 1812 passed. Without the fix, 7 of the 9 new cases fail; 2 are guards (blank id, Chat run). Undoing each part of the fix in turn fails its own case. Whole folders: agent 396 passed; core 7577 passed, 14 failed and 23 errors: the 37 known failures on the developer's machine, the errors from a missing optional package; harness 9233 passed, 42 failed, all known | known failures on the developer's machine |
| 4 and 8 Dec, session header | ChatGPT login and OpenRouter | Two rounds in one session | A session ID reached the backend. Later checks on the login reported cached tokens even for unseen text. | Those counts cannot establish savings. |
| 18–19 Dec, tools mid-task | Separate announcement branch | Request builder, fake server and ReActAgent | 46 cases including lost or damaged notes, resets and both client paths. | Separate from this change |
| 18 Dec, tools mid-task live | OpenRouter and ChatGPT login | Add a price tool after the first call | With announcements forced on OpenRouter, the first call using the new tool reported 2,482 and 2,479 cached tokens versus zero for the full list. All ten login runs used the new tool. A made-up item type produced four 400s and four successful retries. | Only OpenRouter demonstrated a saving. The login counted unseen prompts as cached. The deliberate refusal was a stand-in. |
| 2026-12-08, browser screenshots | the browser-screenshot fix, on `develop`; Windows 11, Python 3.11, `PYTHONUTF8=1` | pytest on the browser, ReAct, core tool and core LLM tests and the related harness tests; then the screenshot tests alone | 3390 passed, 4 failed: stream-watchdog tests that fail on `develop` too. The screenshot tests: 189 passed. Other runs: see its B record | — |
| 2026-12-08, browser screenshots, live | the browser-screenshot fix, on `develop`; Windows 11, Python 3.11; real OpenRouter calls | the bug's reproduction: the browser agent opens a page whose only content is a picture of a code, takes a screenshot and reads the code; OpenRouter `openai/gpt-5.6-luna`, in Chat mode and in Responses mode; request bodies recorded | Chat mode, 3 runs: the image reached the model, it read the code, and the evidence names the page's real URL. Responses mode, 6 runs: every request went to `/responses`, but each time the model asked Playwright to save a screenshot of the page body to `page.png`. Playwright then returns only a link to the file, so no image went and the model could not read the code. The tool list and system prompt were the same as in Chat mode. With "pass only type png" added to the task, 5 of 5: the image went as a picture message after the tool results, the code was read, and the evidence names the page's real URL | one model only |
| 17–18 Dec, tool images | Windows, Python 3.11 | Fitting, layout, call IDs, probe and screenshot tests | 45 new cases. Removing their changes broke 44, with one guard. | Local timing failures also reproduced on the base. |
| 17 Dec, tool images live | DeepSeek, OpenRouter and ChatGPT login | Read a code from a picture and submit it to a second tool | 15 runs, 44 requests, all accepted. DeepSeek Flash, Qwen, Kimi and GPT read the codes, including fitted pictures at 8,192, 6,000 and 1,750 pixels on their longer side. DeepSeek Pro reported unsupported images in both layouts. | No layout refusal observed. |
| 15 Dec, files, audio and video | Original files branch | Local suite and isolated removals | 389 cases in 137 functions. Removing 289 of 292 individual changes broke a case. The three others preserved behavior for valid inputs. | Before integration with develop |
| 8–15 Dec, files and media live | Earlier files branch, OpenRouter, ChatGPT login and DeepSeek | Read codes from tool and user attachments | The PDF task completed 20 of 20 times. Later runs read spoken and filmed codes after tool outputs. OpenRouter refused unsupported model and media combinations, then accepted the notes. DeepSeek Flash and Pro received extracted text or notes without base64. | No direct MiniMax, DashScope or OpenAI API tests. |
| 29 Dec, integration | Windows, Python 3.11.18, local fixtures | Changed tests, MCP timeout forwarding, image placement, multimodal tool results and saved request copies | 625 focused cases and 34 saved-request checks passed with no fixture changes. The wider suite passed 3,270 cases with 4 skips and 5 failures. The same suite on develop passed 2,880 with 4 skips and 4 failures. All five idle-time assertions failed on develop across the main run and a repeat of the framing tests. One additional first-output timing failure in the standalone watchdog suite passed in isolation on both trees. | No new live calls. |
| 2026-12-04 to 2026-12-08, stream updates: the LLM, KV-cache, tracer and observability tests; whole folders | the stream-updates change; Windows 11, Python 3.11, fake model servers | pytest on each commit alone except one docs-only commit (the first four on the tests they touch, the later six on the LLM and KV-cache tests); on the whole change, those four folders, then `core`, `harness` (same exclusions) and `agent` | Each commit passed (the LLM tests 1244 on the first; the LLM and KV-cache tests 1315 on the last). The chunk-count, tracer and trace-export tests, and the tests added with each fix, fail with their commit undone. The four folders: 1606 passed, 1 failed: a span-record test that also fails without the change (equal start and end times on Windows). Whole folders: core 7640 passed, 15 failed and 23 errors: the 37 known failures, plus a lock-cleanup test that passes alone with and without the change (3 of 3 each); harness 9233 passed, 42 failed, all known; agent 387 passed | known failures on the developer's machine, outside the LLM clients |
| 2026-12-08, stream updates, live | the stream-updates change; Windows 11, Python 3.11; real OpenRouter and DeepSeek calls and a real ChatGPT login | 20 cases, five runs each; each stream read with updates on; order, deltas and the rebuild checked; the same bytes replayed with updates off and compared | 100 of 100. OpenRouter `deepseek/deepseek-v4.1-flash`, `z-ai/glm-5.3`, `moonshotai/kimi-k3` and `qwen/qwen3.8-flash` (text, two tools), `openai/gpt-5.6-luna` (text, two tools, and a reply cut by the output limit: `response_done`, `incomplete`). DeepSeek `deepseek-flash`: text, two tools. ChatGPT login `gpt-5.6-luna`: text, two tools, high effort with summary deltas. Four cases cut the stream on purpose after the first text delta: the failure was reported, then a `stream_interrupted` update came. The two that read on (OpenRouter DeepSeek and Kimi) then raised the error; the two that read only up to the update (the ChatGPT login and DeepSeek's own endpoint) got no error. With updates off: the same chunks and the same error | **No key:** the native Kimi, Qwen and GLM endpoints |

Saved request copies (from phase 1's Chat safety net):

- **The reasoning change:** three Responses copies moved on purpose, listed in the deviations. No Chat copy moved.
- **The tools-mid-task, tool-images, files, stream-updates and session-header changes:** no copy moved.
- The original browser screenshot fix predates the saved copies.

## Verification conclusion

The local checks cover request construction, message cleaning, refusal retries, tool execution, off-loop file handling and context trimming. The earlier live checks exercised both native media and text fallbacks. Stream updates were checked on 100 streams including deliberate interruptions. The separate tool announcement work demonstrated cache savings on OpenRouter only.

The tests do not establish a cache saving on the ChatGPT login. No server refused a real announcement during the live runs. The made-up type tested the retry path only. Live list-output and summary refusals, the native endpoints listed below, Linux and macOS remain unverified here.

### Docs sync

Updated, in English and Chinese:

- `llm.md`, by the reasoning, tools-mid-task, tool-images, files and stream-updates changes;
- `tool.md`, for `make_tool_image`, `tool_output_with_attachments` and `make_tool_attachment`;
- `rails.md`, for file, audio and video trimming and the tool-only setting,
- the Connect to LLM guide, for session headers and stream updates,
- the Async Callback Framework guide, by the stream-updates change.

The browser screenshot fix updated its own pages and specs. This attachment change leaves S_05 and S_04 unchanged.

## Known leftovers

| Item | Nature | Impact and handling | Follow-up |
| --- | --- | --- | --- |
| The token budget counts saved reasoning even when it isn't sent (switch off, or a target that drops sealed-only reasoning) | accepted | Why: the counters see only the messages, not the switch or the target. Counting too much can only make compression start a little early, never late | none planned |
| The `[Earlier reasoning]` prefix is fixed English text | accepted | Why: the design (O-1) asks only that the text be marked as earlier reasoning, and the marker goes to the model inside requests. No option changes it | none planned |
| Not tried live: api.openai.com (`context: "all_turns"` and its model list, the summary retry, announcements), Kimi announcements, the native Kimi, Qwen and GLM endpoints for images, files and user-message audio and video | blocked: no key | We have no OpenAI, Moonshot, DashScope or Zhipu key. Unit tests and fake servers in each provider's style cover these, and the same abilities ran live through OpenRouter and on DeepSeek's own endpoint | live checks with keys; the live provider matrix in phase 5 |
| OpenRouter keeps the whole tool list | blocked by OpenRouter: it doesn't document the item | Its OpenAI models took an announcement live, with the row forced on, and kept the cache. The item stays off until OpenRouter documents it | turn it on if OpenRouter documents the item |
| Refusals inside an open stream | Follow-up | The retry handles request opening only. For example, the ChatGPT login can report a size error after HTTP 200. | Handle early stream failures separately. |
| MiniMax body size | Partial limit | The video budget leaves room for other parts but does not measure the complete 128 MB body. | Count the rest of the body. |
| Code that counts or times chunks must skip update-only ones | handed over | the stream-updates change documents it only | done by the agent-updates change in phase 4: the MoA proposal model, ReActAgent's first-token time and chunk count, the browser policy model; the context engine reads ReActAgent's count |
| No closing update when `Model.stream` times out | handed over | a caller that opened items can't close them | the agent-updates change adds its own `stream_interrupted` update with reason `timeout` |
| A transform that rewrites chunk text leaves the update deltas raw | open decision, documented | callers that show deltas can see text a transform removed; the agent-updates change kept it as is | decide before the outside-apps change passes updates to other apps |
