---
id: F_20261217_0952_responses-shared-building-blocks
title: "Responses phase 2: complete streams, saved reply items and provider settings"
type: F
author: AlbertYulius
author_email: albert.yulius.ramahalim@huawei.com
date: 2026-12-17
designs:
  - D-20261127-1102-responses-native-support
modules:
  - openjiuwen/core/foundation/llm
  - openjiuwen/core/single_agent
  - openjiuwen/core/context_engine
  - openjiuwen/core/session
  - openjiuwen/extensions/observability
  - openjiuwen/harness/rails
  - openjiuwen/harness/moa
files:
  - openjiuwen/core/foundation/llm/model_clients/base_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/openai_account_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/openai_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/responses_model_client.py
  - openjiuwen/core/foundation/llm/reasoning.py
  - openjiuwen/core/foundation/llm/reasoning_profiles.py
  - openjiuwen/core/foundation/llm/schema/config.py
  - openjiuwen/core/foundation/llm/schema/message_chunk.py
  - openjiuwen/core/foundation/llm/utils/__init__.py
  - openjiuwen/core/foundation/llm/utils/endpoint_profiles.py
  - openjiuwen/core/foundation/llm/utils/request_parameter_fallback.py
  - openjiuwen/core/foundation/llm/utils/responses_items.py
  - openjiuwen/core/foundation/llm/utils/responses_plan.py
  - openjiuwen/core/foundation/llm/utils/responses_settings.py
  - openjiuwen/core/foundation/llm/utils/responses_transport.py
  - openjiuwen/core/foundation/llm/utils/responses_utils.py
  - openjiuwen/core/single_agent/agents/react_agent.py
  - openjiuwen/core/context_engine/processor/compressor/current_round_compressor.py
  - openjiuwen/core/session/tracer/handler.py
  - openjiuwen/extensions/observability/callback_handler.py
  - openjiuwen/harness/rails/model_anomaly_detection_rail.py
  - openjiuwen/harness/moa/proposal.py
path_date: '2026-12-17'
path_topic: responses-native-support_responses-shared-building-blocks
path_date_note: 保留原日期；固定 Git 原稿见 migration_revision / migration_blob。
path_time: 09:52
path_time_note: 保留原稳定 ID 和原文件名的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261217_0952_responses-shared-building-blocks.md
  migration_revision: 8054ab9ba02c1e3aad2514582e5be83a7816010b
  migration_blob: a13c521baf74fb3ad7e1b3698db13f947fcd9709
  migration_sha256: 3decfae90d1db7b05f3647c622ff9ee2aba07bf32ca1732cca122219f7486b9c
- migration_source: .agents/agent-docs/features/F_20261217_0952_responses-shared-building-blocks.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: a13c521baf74fb3ad7e1b3698db13f947fcd9709
  migration_sha256: 3decfae90d1db7b05f3647c622ff9ee2aba07bf32ca1732cca122219f7486b9c
migration_source: .agents/agent-docs/features/F_20261217_0952_responses-shared-building-blocks.md
migration_revision: 517d3dffb1a7368ed02e4a32b9d00109243743d0
migration_blob: a13c521baf74fb3ad7e1b3698db13f947fcd9709
migration_sha256: 3decfae90d1db7b05f3647c622ff9ee2aba07bf32ca1732cca122219f7486b9c
---

# Responses phase 2: complete streams, saved reply items and provider settings

## Basis

- Design: [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) (native Responses API support, issue #2898). The phase-2 rows of the roadmap in section 6.1 ("Shared building blocks", items 5 to 7), with:
  - section 5.7 (F5) and the 6.2 table for stream reading;
  - section 5.2 (D-06, D-07) for the saved reply items, the rules table, the options block and the request plan;
  - sections 5.3 (D-03, D-04, D-05) and 5.9 for provider settings.
- Specs: none changed. No spec covers the LLM model clients.
- Date: 2026-12-17.
- Delivered: phase 2, in the three changes below, in the order they were built (stream reading, then the saved items, then provider settings). The stream-reading change is merged as #3880 and the saved items as #3960; the provider-settings change carries this record.

## Decision ownership

This record continues the phase 1 record, `F_20261215_1306_responses-separate-connector`. Phase 1's decisions stay there. This record adds the decisions made while building phase 2 and the points where the work differs from the design. It closes one phase 1 leftover: affinity fields passed by hand to `invoke` or `stream` no longer reach a Responses request (change 3).

## What was built

1. **Responses streams read completely, and broken streams recognised.**
   - Reading:
     - A tool call keeps the number it got when it started (`index`, which chunk merging matches fragments by). Its done event still finds it when the item id changes or a call id is missing, so its arguments are not read twice. Two tool calls streamed at once already stayed apart, since chunk merging (#3752) matches fragments by provider index, then call id.
     - Text, refusal, reasoning or tool-call arguments sent only at `response.output_item.done` are kept, once.
     - Reasoning sent as `content[]` `reasoning_text` (DeepSeek, GLM) is read.
     - Reasoning summary parts are joined by a newline, as `parse_response` joins them.
   - Broken streams raise the new `ResponsesStreamInterruptedError`, with `reason` `connection_lost`, `missing_closing_event` or `garbled_event` and the `partial` reply. A garbled line's error is at most 500 characters. A cancelled stream is an error marked "don't retry". Events after the closing event are ignored.
   - `ModelAnomalyDetectionRail` retries a broken stream as long as no answer text was shown in that model call, so a stream cut after reasoning only is retried.
2. **Everything the model returns is saved with each reply.**
   - Every Responses reply, from both clients and through `invoke()` and `stream()`, carries `metadata["responses_items"]`: `version` 1, `origin` (provider key, host, model), `reasoning_tokens` and the `items`.
   - The items come from the closing event's list, or else from the done events, in output order. Items sent only in the closing event are read into the message when item ids tell them apart from what was streamed.
   - On the way to storage:
     - chunk merging keeps both chunks' metadata keys;
     - ReActAgent stores `response_id`, `response_model`, `provider_metadata` and `provider_content`.
   - The items are kept out of Chat requests, the Responses logs and the default context compressor's prompt. Exported trajectories and trace frames show a summary.
   - Three structures for the later features, with no feature fields yet: the rules table (`ResponsesEndpointRules`), the options block (`ModelClientConfig.extensions.responses`) and the request plan (`ResponsesRequestPlan`), passed to `convert_messages` with each request.
3. **Provider settings sent correctly in Responses mode.**
   - Each setting that only Chat Completions defines gets one rule, wherever it is set (the config's `extra_body`, the config's extra fields, a call keyword or the call's `extra_body`):
     - translated: the thinking switches and `max_completion_tokens`;
     - tried and dropped after one refusal, per model: `seed`, `logit_bias` and the like;
     - never sent: `n`, `thinking_budget`, `thinking_strategy`, the affinity fields, Chat's internal KV-cache keywords.
   - The call's thinking switches beat the model config's reasoning setting.
   - Thinking off sends `reasoning: {"effort": "none"}`, or no `reasoning` for a model the capability table lists as always thinking. A refused `"none"` is retried once without `reasoning` on every call, and the model is remembered once the retry works.
   - Capability rows:
     - new, all always thinking: GLM-5.3 and GLM-5.4 (on Zhipu, a row with GLM-5.3-Flash's capability), MiniMax M3.1-Flash and four newer OpenAI models;
     - changed: qwen3.8-max through OpenRouter now always thinks, and Kimi K3 through OpenRouter can turn thinking off;
     - a row can carry a capability for Responses mode only, so most of these rows change Responses requests only.
   - Built-in tool types pass through as given. Function tools keep extra keys such as `defer_loading`.
   - The MoA proposal step reads `max_completion_tokens` as the client sends it, a `None` on the call included.

## Development decisions

Stream reading:

- **The error lives next to its parent.** `ResponsesStreamInterruptedError` is a subclass of `OpenAIAccountResponsesError` and is exported from `openjiuwen.core.foundation.llm.utils`. Like its parent it is not a `BaseError`, so both model clients wrap it in a `MODEL_CALL_FAILED` error with it as the cause.
- **`reason` is a plain string with class constants,** not an enum, so a new reason needs no new type.
- **A cancelled stream is not "interrupted".** It raises `OpenAIAccountResponsesError` with a new optional `details={"should_retry": False}`, the marker the retry rail already reads, so the three reasons stay the only ones.
- **The body is still read after the closing event,** and everything in it is ignored. Reading it keeps the HTTP/1.1 connection reusable, as the OpenAI SDK does.
- **The body is split into lines only at `\r\n`, `\n` and `\r`, not by `httpx`'s line reader.** That reader also splits at U+2028, U+2029 and U+0085. JSON allows these characters inside strings, so a split there would cut one event in two, and both halves would read as garbled. A `\r\n` split between two reads still counts as one line end.
- **The partial reply is built from lists,** not by adding chunks, so a long stream does not cost quadratic time.
- **A done event repeats a streamed one only when its type, call id and content also match.** Ids alone are not enough: some gateways reuse them.
- **Tool calls are told apart by their number, not by item id.** Each tool-call fragment carries its call's position (`index`, also its provider index) and its call id, which `AssistantMessageChunk.__add__` already matches by. A streamed call keeps the number it got at its `added` event, and its done event finds it by item id unless both events carry call ids that differ; a call sent whole in its done event gets the next free number. A merge rule by item id would add nothing, since Responses fragments always carry a call id. A done event that leaves no arguments to add sends no tool-call fragment.

Saved reply items:

- **What each item type keeps:**
  - reasoning items and unknown types (such as `web_search_call`): the whole item, `encrypted_content` included, because the next step sends them back as they came;
  - `message`: `role`, `status` and `phase` only, since the text is the message's `content`;
  - `function_call`: `call_id`, `name` and `status`, since the arguments and item id are on the `ToolCall`.
- **The closing event's list wins when it is not empty,** because it is the provider's final word. A stream without its closing event saves nothing.
- **The list is paired with the stream by item id only.** When a streamed item had no id, or one the list does not hold, the reply keeps exactly what was streamed. Content and position are never compared, because matching on them can read text twice or drop an answer. A tool call is read once per `call_id`.
- **`origin` follows the rules row.** A ChatGPT login, set up by provider or by auth mode, saves the provider `openaiaccount`, so one backend never shows two origins.
- **The options block refuses unknown keys** (`extra="forbid"`, like `ReasoningConfig`), so a misspelt key fails when the config is built. An empty block builds as no switches. The class is not exported.
- **The `openai` rules row needs one of OpenAI's own API hosts** (`is_openai_api_host`), because a `client_provider="OpenAI"` config may point at any compatible server. The Responses sampling rule uses the same test. Chat's own substring test stays, so Chat requests do not change.
- **The plan holds a copy of the options,** so a config changed later does not change a plan in use.
- **The trace summary is made in one place,** `reply_items_summary()` next to the value's definition, and used by both the trajectory export and the trace frames. Stores keep the items whole, because the next step reads them.

Provider settings:

- **One capability table for all modes.** A row can carry a separate `responses_capability`, which only Responses mode reads, rather than a Responses-only copy of the table that could drift. So Chat requests change only for the models the design names: GLM-5.3 and GLM-5.4 on Zhipu, the gpt-6 models on the OpenAI provider and Kimi K3 through OpenRouter. Anthropic requests don't change.
- **Rows come from vendor docs or live checks.**
  - Kimi K3 can turn thinking off only through OpenRouter, which marks its reasoning optional; Moonshot documents only low, high and max.
  - qwen3.8-max always thinks only through OpenRouter, which refused `"none"` live; DashScope documents `"none"`.
  - Models that only a catalogue marks always-on are not added, since one refused request per client is cheap.
- **The call beats the model config.** A thinking switch on the call beats any `reasoning` in the config, a raw dict included, so a call can turn thinking off, or back on, whatever the config says, as it already can with `reasoning=`. The switch replaces the config's setting whole: keys such as `summary` don't carry over, since mixing keys from two places would be a new rule. The call's switches replace the config's as a group.
- **Precedence within the call, and within the config, strongest first:**
  1. a raw `reasoning` dict, sent as given;
  2. a thinking switch, with the existing "reasoning config ignored" warning when it overrides a `ReasoningConfig`; among the switches, any "off" wins;
  3. the `ReasoningConfig`;
  4. the ChatGPT login's default `{effort: "medium", summary: "auto"}`, only when none of these is set, so it gives way to an "off" switch.
  An explicit effort beats `thinking: {type: "enabled"}`. A switch whose value isn't understood, such as `enable_thinking: 1`, is left out with a warning.
- **`max_tokens` beats `max_completion_tokens`** (call, then config), with one warning when both are set and differ and the client sends an output limit.
- **`n` is never sent.** Responses returns one answer per request, and the ChatGPT login refuses `n` in words the tried-field retry can't match ("Unsupported parameter: n", with no `param` and no quotes), so the call failed.
- **`top_logprobs` is tried, like the Chat-only fields,** although Responses has a field of the same name: it goes out as given either way, and the retry after a refusal costs nothing where a provider accepts it.
- **A refusal counts only when the error names what was sent.** A tried field counts when the error names it in `param` or in its text, with the model's name left out of the text. A refused `"none"` counts only when the error is about the effort: `param` `reasoning.effort`, a quoted `'none'` with `param` `reasoning` or with the word "effort" in the text, or a text saying reasoning cannot be disabled. Other errors with thinking off fail as before.
- **A refusal is remembered only once the retry works.** A refused field is left out of later calls only after a request without it has worked. A refused `top_p` or `temperature` is remembered with the reasoning settings, since OpenAI accepts them only at effort `"none"`, and the settings kept are those of the request that worked. So for a model that refuses both `temperature` and `"none"`, the next call leaves both out at once and needs one request.
- **Memory and warnings are bounded.** The memories of refused fields and of refused `"none"` keep the latest 128 entries, and each dropped setting warns once per client.
- **The capability catalog stays Chat and Anthropic only.** `get_provider_reasoning_rules()` and `get_reasoning_capability_catalog()`, which a frontend uses to look up a model's reasoning options, list the Chat Completions and Anthropic options only. Some models offer other options in Responses mode, so both docstrings now say so and point to `get_reasoning_capability(protocol="responses")`. No Responses entry was added to the catalog, since nothing in the repository would read it; one can be added later without changing the existing entries.

Not chosen:

- Translating `thinking_budget`: Responses has no budget setting.
- Keeping refusal memory across clients: a new client pays one refused request again, which is cheap and needs no shared state.

## Deviations from the design

- **Stream reading, against section 6.2:**
  - the error is exported from `openjiuwen.core.foundation.llm.utils`, not from `openjiuwen.core.foundation.llm`;
  - `reason` is not an enum;
  - a cancelled stream raises the parent error, not the new one.
- **The retry rail.** The design left it unchanged until roadmap item 15. It got one small change: retry while no answer text was shown. Before, streamed reasoning counted as shown output, so reasoning models' broken streams were never retried. This is the behaviour sections 5.7 and 7 expect.
- **`parse_response` changes too.** It shares the item readers with the stream, so it now reads `reasoning_text` and refusal parts.
- **Chunk merging by item id (section 5.7) is left out.** The stream-reading change had its own rule, matching tool-call fragments by item id, then call id. It was dropped, and the repository's rule from #3752 kept: chunk merging matches fragments by provider index, then call id, and the stream reader gives every fragment of a call that call's number, so calls streamed at once stay apart without it. Section 7's row for it ("Chunk merging joins tool-call fragments by item id", #3880) no longer applies: Chat and Responses fragments merge by the same rule.
- **Items sent only in the closing event.** Recovering them was not in the design's plan for the saved items. The stream-reading change left it open, and the saved-items change does it, because both read the same list.
- **The saved-items change alters more than section 5.2 says.** Section 5.2 builds the shared blocks "with no change in behaviour". Besides recovering the closing event's items:
  - ReActAgent stores `response_id`, `response_model`, `provider_metadata` and `provider_content` for every protocol (Chat, Anthropic, IntelliRouter and Responses), not only for Responses replies;
  - a plain-dict history sent to Chat leaves out those four fields too, not only `responses_items`, which is the change section 7 lists;
  - the default context compressor's prompt keeps only each message's role, content, tool calls and a tool result's call id, so reasoning text, usage and metadata no longer reach its model;
  - in Responses mode, a server that isn't OpenAI's but has `openai.com` in its address now gets both temperature and top_p, since the sampling rule uses the one OpenAI-host test that section 5.2 asks for;
  - an unknown key in `extensions.responses`, ignored before like any unknown key, now fails when the config is built, since section 5.2 asks the new block to check its keys.
- **New public names not in the design's table (section 6.2),** all additive:
  - `provider_key()` in `openjiuwen.core.foundation.llm.reasoning`, the public provider-key helper that section 5.2 asks for;
  - `ResponsesStreamParser.finished` and `ResponsesStreamParser.partial_output()`;
  - an optional `details` argument and attribute on `OpenAIAccountResponsesError`;
  - optional keyword-only arguments on names exported from `llm.utils`: `reply_origin=` on `OpenAIAccountResponsesTransport.create_response()` and `stream_response()`, `origin=` on `ResponsesStreamParser`, and `plan=` on `build_request_body` and `convert_messages` (section 5.2 describes the plan, but the table does not list it).
- **Provider settings change Chat requests for the models the design names.** Anthropic requests don't change. In Chat mode:
  - GLM-5.3 and GLM-5.4 on Zhipu, which always think, use GLM-5.3-Flash's format: "off" sends nothing (was `thinking: {type: "disabled"}`), and an effort goes out as `reasoning_effort` next to `thinking: {type: "enabled"}` (was `thinking: {type: "enabled"}` alone);
  - gpt-6-astra, gpt-6.1-sol, gpt-6.2-astra and gpt-6.2-sol on the OpenAI provider, which always think: "off" sends nothing (was `reasoning_effort: "none"`);
  - Kimi K3 through OpenRouter: "off" sends `reasoning: {effort: "none"}` (was nothing).
  None of the saved request copies covers these models.
- **The Chat and Anthropic clients' thinking-off retry remembers differently.** Inside `disabled_thinking_fallback_scope` they still retry a refused thinking off, and recognise the refusal as before. They now remember the model only once the retry works, and at most 128 models (no limit before). A `temperature` refused before thinking off is remembered with the request that worked, so the next call no longer sends it.
- **Leftover Chat keys no longer override a `ReasoningConfig` in Responses mode.** `chat_template_kwargs` without `enable_thinking`, `thinking_budget` and `thinking_strategy` used to make the config ignored; now only a thinking switch overrides it. Chat mode is unchanged.
- **The call beats the model config.** The design keeps Chat mode's precedence: a raw `reasoning` dict is sent unchanged, and a switch beats a `ReasoningConfig`. That order still holds within the call and within the model config, but a switch on the call now beats a `reasoning` dict in the model config and replaces it whole.
- **`n` is never sent.** The design lists it as tried. The ChatGPT login refuses it in words the retry can't match, so it is dropped with one warning per client, and the design's rule for names shorter than three letters isn't needed.
- **Provider facts that differ from the design,** found in a live check of 125 requests:
  - Kimi K3 through OpenRouter accepts `"none"`; section 5.3.4 lists it as always thinking;
  - qwen3.8-max through OpenRouter refuses it; the capability table let it turn thinking off;
  - GLM-5.4 refuses it too; the design does not name it.
  The same check confirmed the four newer OpenAI models that section 5.9 names as refusing it.

## Evidence

| Date / scope | Version and environment | Command or record | Result | Gaps |
| --- | --- | --- | --- | --- |
| 2026-12-15, stream reading: the LLM tests, the ReAct stream-close test, the Symphony temperature test and the anomaly-rail test | the stream-reading change as merged; Windows 11, Python 3.11, fake model servers | pytest on those files and folders | 1400 passed, 3 skipped, 6 failed; without the change 1319 passed, 3 skipped, 3 failed. All are known failures on the developer's machine that fail without the change too. 68 of the 89 new or changed tests fail without the change; 21 are guards | Windows only |
| 2026-12-15, stream reading, whole folders | the stream-reading change as merged; Windows 11, Python 3.11, fake model servers | pytest on `core`, `agent_teams` and `harness` (without the personal-context worker tests and one test that can hang) | 23303 passed, 79 failed, 4 errors. 72 of the 83 fail without the change too; the other 11 pass when run by name, or fail now and then with and without the change | Windows only |
| 2026-12-15, stream reading, live | the stream-reading change as merged; Windows 11, Python 3.11; real OpenRouter calls and a real ChatGPT login | a text prompt and a two-tool prompt; the merged stream compared with `response.completed`'s output | OpenRouter (`openai/gpt-5.6-luna`, `deepseek/deepseek-v4.1-flash`, `qwen/qwen3.8-flash`): 6 of 6 equal. ChatGPT login (`gpt-5.6-luna`, `gpt-6.3-astra`): 4 of 4 equal, and `invoke()` finishes normally | dropped, cut-off, garbled and cancelled streams, and interleaved tool calls, not seen live |
| 2026-12-16, saved items: the `core/foundation`, `core/single_agent`, `core/session`, `core/context_engine`, `agent`, `harness/rails` and `harness/moa` tests, with the message-origin and session-state tests | the saved-items change on `develop`; Windows 11, Python 3.11, fake model servers | pytest on those folders and files | 6131 passed, 11 skipped, 12 failed; without the change 6081 passed, 11 skipped, 10 failed. All are known failures on the developer's machine that fail without the change too. 40 of the 52 new cases fail without the change; 12 are guards | Windows only |
| 2026-12-16, saved items, live | the saved-items change on `develop`; Windows 11, Python 3.11; real DeepSeek and OpenRouter calls and a real ChatGPT login | a text prompt and a two-tool prompt through `invoke()` and `stream()`; the saved items compared with the closing event's `response.output` | 8 of 8 on each: DeepSeek direct (`deepseek-flash`, `deepseek-v4-pro`), the ChatGPT login (`gpt-5.6-luna`, `gpt-6.3-astra`) and OpenRouter (`openai/gpt-5.6-luna`, `deepseek/deepseek-v4.1-flash`), each with its origin. DeepSeek's reasoning items are saved whole, `encrypted_content` included, and no log line names them | the ChatGPT login tried with one account only |
| 2026-12-16, provider settings: the LLM tests, the Symphony temperature-cache test and the MoA tests | the provider-settings change on `develop`; Windows 11, Python 3.11, fake model servers | pytest on those files and folders | 2240 passed, 3 skipped, 4 failed; without the change 2059 passed, 3 skipped, 6 failed. All are known failures on the developer's machine that fail without the change too. 154 of the 182 new cases fail without the change, and 12 more when only the capability rows go back; 16 are guards | Windows only |
| 2026-12-16, provider settings, live | the provider-settings change on `develop`; Windows 11, Python 3.11; real OpenRouter and DeepSeek calls and a real ChatGPT login | OpenRouter and the ChatGPT login: 17 calls (19 requests) through `Model`; DeepSeek direct: 7 calls; request bodies recorded | Thinking off sent `effort: "none"` with 0 reasoning tokens on 4 models, and no `reasoning` to the 3 models listed as always thinking, with no refusal. Switches went out translated, without the raw key, and a call's "off" replaced the config's `reasoning`, with the warning. A refused `seed` and a refused `"none"` were retried once without them and remembered. ChatGPT login: its default reasoning, "off", and `n=2` answered with `n` dropped and one warning. DeepSeek direct: thinking off and both switches as `effort: "none"`, `max_completion_tokens` as `max_output_tokens`, `seed` accepted, `n` dropped | built-in tools: see the next row |
| 2026-12-16, built-in tools, live | the provider-settings change on the saved-items change, before that merged, with the same code as on `develop`; Windows 11, Python 3.11; real DeepSeek and OpenRouter calls | 9 calls through `Model.invoke(tools=...)` with tools whose type is not `function`, request bodies recorded; the six DeepSeek calls ran twice | All 15 requests sent the tools as given and were accepted. The search tools searched where supported: `web_search` on deepseek-v4-pro, `deepseek_web_search` on deepseek-flash, and `openrouter:web_search` and OpenAI's `web_search` on OpenRouter. DeepSeek dropped the tools a model doesn't support with no error. In the first run two deepseek-flash search calls returned no answer and no error; in the second every call answered | Qwen, vLLM and SGLang not called |
| 2026-12-17, all three changes, whole folders | the provider-settings change on `develop`, which holds the other two; Windows 11, Python 3.11, fake model servers | pytest on `agent`, `core`, `harness` (without the personal-context worker tests and one test that can hang) and `symphony` (without `test_config.py`), with and without the provider-settings change, one after the other | agent 405 passed on both sides. core 8781 passed, 19 failed, 4 errors (without the change 8606 passed, 18 failed, 4 errors). harness 9674 passed, 51 failed (without: 9671 passed, the same 51 failed). symphony 912 passed, 4 failed (without: 913 passed, 3 failed). Every failure also fails without the change, by name or when run alone, apart from one Symphony test that passes alone with the change and failed once in 3 runs alone without it | Windows only; `symphony/test_config.py` stops pytest with an internal error on the developer's machine, with or without the change |

The saved request copies from phase 1's Chat safety net compare every address, header and body byte for byte:

- **Stream reading:** no saved copy moved. Two tests that recorded the old "a stream without its closing event is a finished answer" behaviour on purpose now expect the error. A Chat stream that misses only `data: [DONE]` is unchanged.
- **Saved items:** only `chat_plain_dict_history.json` moved, on purpose: its assistant message's metadata is now `{}`.
- **Provider settings:** no saved copy moved.

## Verification conclusion

- Shown:
  - Responses streams read completely, and broken streams raise the new error, by unit tests and by live comparison with the provider's final answer.
  - Reply items saved, stored and kept out of Chat requests, logs, compressor prompts and traces.
  - Provider settings translated, tried or dropped as designed. Live, thinking off gave 0 reasoning tokens on six models, two of them on DeepSeek's own endpoint, and three always-thinking models got no `reasoning` and refused nothing.
  - Chat requests unchanged, except the one Chat-guard copy, the three groups of models the design names, and what the thinking-off retry inside `disabled_thinking_fallback_scope` remembers. Anthropic requests change only in that retry's memory. All are described above.
- Not covered:
  - Linux and macOS.
  - Live broken streams, and built-in tools on Qwen, vLLM and SGLang.
  - **No key:** live calls to DashScope's own Responses endpoint.
- Phase 2's scope is met as far as these checks reach.

### Docs sync

Updated: `llm.md` (en and zh) in all three changes, and the Connect to LLM guide (en and zh) for the saved items. No spec or module `AGENTS.md` describes the model clients, so none changed. The phase 1 record's affinity leftover is marked done.

## Known leftovers

| Item | Nature | Impact and handling | Follow-up |
| --- | --- | --- | --- |
| A break after answer text was shown ends with an error, not a retry | on purpose, as designed | no half-written reply is stored and no half-written tool call is run | roadmap item 15 (retry with a restart notice) |
| An extension that replaces the answer or the tool calls (`apply_turn_step_output`) leaves the saved items as they were | known | saved `function_call` items can name calls the message no longer has | roadmap item 8 matches saved items to tool calls by `call_id` |
| The recorded request body in trace frames holds the whole `input` | not a problem yet | once reasoning is sent back, the frames would carry `encrypted_content` whole | roadmap item 8 |
| On a gateway without consistent item ids, an item sent only in the closing event stays out of the message | accepted: pairing by content or position can read text twice or drop an answer | the saved items still list it | none planned |
| `thinking_budget` has no Responses setting | on purpose: Responses has no budget setting | dropped with one warning per client | none planned |
| Refusal memory is per client | accepted: one refused request per client is cheap, and needs no state shared between clients | a new client pays one refused request again | none planned |
| Built-in tools not tried live on Qwen, vLLM and SGLang, which, like DeepSeek, ignore a tool type they don't support with no error | blocked: no DashScope key, and no vLLM or SGLang server | `llm.md` says so; DeepSeek's behaviour was checked live | needs a DashScope key and a vLLM or SGLang server |
