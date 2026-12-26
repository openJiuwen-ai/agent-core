---
id: F_20261215_1306_responses-separate-connector
title: "Responses phase 1: a separate ResponsesModelClient"
type: F
author: AlbertYulius
author_email: albert.yulius.ramahalim@huawei.com
date: 2026-12-15
designs:
  - D-20261127-1102-responses-native-support
modules:
  - openjiuwen/core/foundation/llm
  - openjiuwen/core/single_agent
files:
  - openjiuwen/core/foundation/llm/__init__.py
  - openjiuwen/core/foundation/llm/model.py
  - openjiuwen/core/foundation/llm/model_clients/__init__.py
  - openjiuwen/core/foundation/llm/model_clients/base_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/dashscope_media.py
  - openjiuwen/core/foundation/llm/model_clients/intelli_router_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/openai_account_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/openai_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/responses_model_client.py
  - openjiuwen/core/foundation/llm/utils/openai_urls.py
  - openjiuwen/core/foundation/llm/utils/provider_utils.py
  - openjiuwen/core/foundation/llm/utils/responses_transport.py
  - openjiuwen/core/foundation/llm/utils/responses_utils.py
  - openjiuwen/core/foundation/llm/utils/stream_closing.py
  - openjiuwen/core/single_agent/agents/react_agent.py
  - tests/unit_tests/fixtures/fake_llm_servers.py
  - tests/unit_tests/conftest.py
path_date: '2026-12-15'
path_topic: responses-native-support_responses-separate-connector
path_date_note: 原稿 .agents/agent-docs/features/F_20261215_1306_responses-separate-connector.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '13:06'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261215_1306_responses-separate-connector.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 7ae7d13f8424abbdfa939fadbc18e40fe6c01d97
  migration_sha256: 46cbb09683d4d895571610b4c41bdc67b61cd2b749813c98e11eaf44ae87c843
- migration_source: .agents/agent-docs/features/F_20261215_1306_responses-separate-connector.md
  migration_revision: 8054ab9ba02c1e3aad2514582e5be83a7816010b
  migration_blob: 79dbcde894185309864fb7dd2f8c0b4fae70e4fc
  migration_sha256: 8a4f92d73cc165d83203f00d7edd1661d41a4844c78ca279cf39fcb6fc0652cf
- migration_source: .agents/agent-docs/features/F_20261215_1306_responses-separate-connector.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 79dbcde894185309864fb7dd2f8c0b4fae70e4fc
  migration_sha256: 8a4f92d73cc165d83203f00d7edd1661d41a4844c78ca279cf39fcb6fc0652cf
migration_source: .agents/agent-docs/features/F_20261215_1306_responses-separate-connector.md
migration_revision: 719e49cdb05c2bfa988c4ddcae158da2125cd54d
migration_blob: 79dbcde894185309864fb7dd2f8c0b4fae70e4fc
migration_sha256: 8a4f92d73cc165d83203f00d7edd1661d41a4844c78ca279cf39fcb6fc0652cf
---

# Responses phase 1: a separate ResponsesModelClient

## Basis

- Design: [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) (native Responses API support, issue #2898), section 5.3 (F1, a separate Responses connector) and the phase-1 rows of the roadmap in section 6.1.
- Specs: none changed. No spec covers the LLM model clients.
- Date: 2026-12-15.
- Delivered: phase 1, in the four roadmap PRs below: #3685, #3703 and #3799, merged into `develop`, and the move, which carries this record.

## Decision ownership

This is a new record. No F, B or S record covers how the Responses clients are built, so this record continues or replaces none. The decisions made in the design stay there and are not repeated here; this record adds the decisions made during development and the points where the work differs from the design.

## What was built

1. **Chat safety net (#3685; tests, and the design).**
   - A fake model server (`tests/unit_tests/fixtures/fake_llm_servers.py`). It answers in the format the address asks for (Chat Completions or Responses; HTTP 404 for any other address), records each request, plays scripted replies, and can break a stream on purpose. A planned break that never happens fails the test.
   - 33 saved exact request copies: 16 Chat, 6 ChatGPT-login and 10 API-key Responses setups, and a routing table of 13 configurations.
   - The ReAct agent tested in both modes.
   - Later changes may alter a saved copy only on purpose.
   - The same PR added the design to `designs/active/`.
2. **Responses requests set up like Chat (#3703).**
   - One set of OpenAI address rules for both protocols (`utils/openai_urls.py`). The base address loses surrounding spaces, a trailing `/` and a trailing `/chat/completions`, and `/responses` is added only once. The ChatGPT-login client uses the same rules.
   - No `Authorization` header with `auth_mode="none"`, or with `auth_mode="custom_headers"` and no key, as in Chat mode.
   - The API-key client sends session headers only to `api.openai.com` and its regional hosts (`*.api.openai.com`). The ChatGPT-login client still sends them.
   - These are sent unchanged and in place: ready-made Responses items (a dict with a `type` and no `role`, or a `message` item whose content is all Responses parts), and `input_image` / `input_file` parts. agent-core image parts become `input_image`. Chat-style `file` parts, audio and video are still dropped (roadmap PR 12).
3. **Responses connections reused and closed (#3799).**
   - One long-lived HTTP client per connection identity (Chat's `connection_key`) and event loop. Idle connections are kept for 60 seconds, and the timeout is sent with each request. With `use_shared_llm_http_client=False`, each call gets its own client, closed after the call.
   - `aclose()` / `aclose_connections()` close these clients.
   - ChatGPT-login clients are keyed by base address, TLS settings and token store, and have their own `connection_key()`, `aclose()` and `aclose_connections()`. For a config without its own auth manager, `aclose_connections()` also closes the clients built while the default token store resolved to another path.
   - No Responses HTTP client keeps cookies (its cookie jar refuses every cookie), so a cookie can't go out with another caller's token.
   - A stream the reader stops early (a break, an error or a cancellation) closes its HTTP response at once, in every protocol. `Model.stream` closes the client stream. `ReActAgent` and the Chat, Responses, ChatGPT-login and IntelliRouter clients close theirs through `closing_quietly` (`utils/stream_closing.py`).
   - A failure while closing a stream, or in `transport.aclose()`, is logged and never replaces the error or cancellation that ended the call.
4. **The move into `ResponsesModelClient`.** The new exported class holds the API-key Responses code. `create_model_client`, and so `Model`, give it to OpenAI-compatible providers with `api_mode="responses"`. `OpenAIAccountModelClient` is now a subclass of it. An `OpenAIModelClient` built with `api_mode="responses"` passes its calls to one (deprecated; one warning per process). DashScope media generation moved into a mixin (`dashscope_media.py`) that both clients use.

## Development decisions

- **KV-cache affinity off in Responses mode (D-05), with the move.** The affinity gateway speaks Chat Completions only, so its code stays in `OpenAIModelClient`. `ResponsesModelClient.supports_kv_cache_affinity()` returns `False` and warns once per client, and the hand-off asks it, so both ways of building the client agree.
- **A hand-off, not a removal,** for `OpenAIModelClient(api_mode="responses")`, so code that builds it directly keeps working. The hand-off client is rebuilt when either config object is replaced. A subclass of `OpenAIModelClient` that overrides how Responses requests are built or sent (headers, `connection_key`, request body, transport) loses those overrides, because the hand-off builds a plain `ResponsesModelClient`. The PR lists this as a behaviour change, and the warning tells users to subclass `ResponsesModelClient` instead. No hook keeps the overrides, since the hand-off is deprecated.
- **`api_mode` on a directly built `ResponsesModelClient`.** Left unset, the client works on a config copy with `"responses"`; any other value is a config error. `OpenAIAccountModelClient` keeps its own check, since its provider or login already selects the Responses rules.
- **One Responses client cache** for `OpenAIModelClient` and `ResponsesModelClient`; the ChatGPT-login client keeps its own.
- **The ChatGPT-login defaults cannot be changed in place.** All ChatGPT-login clients share one set of request defaults, so its default reasoning setting is read-only: otherwise a change made through one client would reach every other client.
- **The endpoint-profile lookup moved to the base class.** Chat requests and DashScope media generation both read which endpoint profile a config uses. The helper that reads it (`_endpoint_profile_name`) moved to `BaseModelClient`, which every model client inherits, not into the DashScope media code, so Chat requests do not depend on that code.

Not chosen:

- A hook that lets the hand-off build a subclass's own client: it would enlarge a path that is being removed.
- A lock around building the hand-off client: see the known leftovers.

## Deviations from the design

- D-05 was planned with the provider-settings change (section 6.1, item 6). It landed with the move, and only in part: `Model` and the ReAct hook add no affinity fields, but fields passed by hand to `invoke` or `stream` still reach the request body. The design says these fields should be removed from Responses requests; the provider-settings change will do that, not this one.
- The design says the move changes nothing that is sent. The affinity fields are the one change. The routing table's three API-key Responses rows also changed: they now name the new class.

## Evidence

| Date / scope | Version and environment | Command or record | Result | Gaps |
| --- | --- | --- | --- | --- |
| 2026-12-15, the LLM tests and the ReAct, KV-cache, model-anomaly rail, MoA, Symphony fallback, external-provider, context-processor and ReAct stream-close tests | the code at this record's commit, on `develop` of 15 Dec; Windows 11, Python 3.11 with `develop`'s pinned `openjiuwen-security`, fake model servers | pytest on those files and folders | 2191 passed, 4 failed: three watchdog timing tests and an SSL CA test, which also fail on `develop` (2155 passed, 5 failed: those four and a ReAct latency test) | Windows only |
| 2026-12-15, the 9 test files that touch KV-cache affinity | same | pytest on those files | 231 passed, as on `develop` | — |
| 2026-12-15, `tests/unit_tests/core`, `agent_teams` and `harness` | same | pytest on the folders, without the `personal_context` capacity worker tests and one `subagent_runtime` test that can hang | 23215 passed, 70 failed, 4 errors. 66 of the 74 also fail on `develop`; the other 8 pass when rerun by name on both sides, apart from one watchdog test that is flaky on both | known failures on the developer's machine, outside the LLM clients |
| 2026-12-15, `tests/unit_tests/agent` | same | pytest on the folder | 401 passed (`develop` the same, apart from one ReAct latency failure) | — |
| 2026-12-15, live OpenRouter, `api_mode="responses"` | the code at this record's commit; Windows 11, Python 3.11; real OpenRouter calls | `Model` with `client_provider="OpenRouter"` and at most 2,048 output tokens, on `openai/gpt-5.6-luna`, `deepseek/deepseek-v4.1-flash` and `qwen/qwen3.8-flash`; a text prompt and a two-tool prompt, invoke and stream | 12 of 12 OK, all through `ResponsesModelClient`; one call through the `OpenAIModelClient` hand-off OK | **No key:** DashScope's own endpoint not called |
| 2026-12-15, live DeepSeek, `api_mode="responses"` | the code at this record's commit; Windows 11, Python 3.11; real calls to DeepSeek's own endpoint | `Model` with `client_provider="DeepSeek"`, `api_base="https://api.deepseek.com"` and at most 2,048 output tokens, on `deepseek-flash` and `deepseek-v4-pro`; a text prompt and a two-tool prompt, invoke and stream | 8 of 8 OK, all through `ResponsesModelClient`; each two-tool run makes both calls | — |
| 2026-12-15, live ChatGPT login | the code at this record's commit; Windows 11, Python 3.11; a real ChatGPT login | a text prompt and a two-tool prompt | `gpt-6.3-astra` and `gpt-5.6-luna`: streams equal to `response.completed`; invoke OK | one account |
| 2026-12-15, live connection reuse (#3799) | the code at this record's commit; Windows 11, Python 3.11; real OpenRouter calls and a real ChatGPT login | OpenRouter, `openai/gpt-5.6-luna`, and the ChatGPT login, `gpt-5.6-luna`, through `Model`; TCP connections counted in httpcore | on both: one client and one connection for three calls; no busy connection after an early stop (on OpenRouter in Responses and Chat mode); calls in separate `asyncio.run()`s work | — |

The saved copies were taken from the code before phase 1. They compare the address, the JSON body and the headers agent-core sets; secret header values are redacted.
- #3703 changed three copies on purpose: two API-key Responses copies, and one routing-table row.
- #3799 changed none.
- The move changed only the routing table's three API-key Responses rows (the class name).

The same unit tests recheck any change to request building, routing or the fake servers.

## Verification conclusion

- Shown:
  - Chat and ChatGPT-login requests unchanged.
  - API-key Responses requests changed only where #3703 meant to, and by the move only in the affinity fields.
  - Routing as designed.
  - Connections reused and closed.
  - Live calls through the new class on OpenRouter (three model families), on DeepSeek's own endpoint, and with a ChatGPT login.
- Not covered:
  - Linux and macOS.
  - Live calls to DashScope's own Responses endpoint (no key).
- Phase 1's scope is met as far as these checks reach.

### Docs sync

Updated:
- `llm.md` (en and zh): the shared clients (#3799), and a short `ResponsesModelClient` section (the move).
- The LLM protocol consolidation pages and the `llm` README tables (the move).

No spec or module `AGENTS.md` describes the model clients, so none changed.

## Known leftovers

| Item | Nature | Impact and handling | Follow-up |
| --- | --- | --- | --- |
| Affinity fields passed by hand to `invoke` / `stream` reached the Responses body | done in a later phase | OpenAI refused such a request, but nothing in the repository passes them; see the deviations | removed by the provider-settings change (roadmap PR 6); see `F_20261217_0952_responses-shared-building-blocks` |
| The `OpenAIModelClient` hand-off has no removal release | accepted | code that builds it directly keeps working; one warning per process | remove in a later release |
| Subclass overrides do not apply to Responses calls through the hand-off | accepted behaviour change, documented in `llm.md` | the warning names `ResponsesModelClient` | put the overrides in a `ResponsesModelClient` subclass |
| The hand-off client is built without a lock | accepted | threads that share one client can build two at once: at most one extra refused request; answers are never wrong | none planned |
| The DashScope profile refusal names `OpenAIModelClient` even when `ResponsesModelClient` raises it | accepted | wording only; the refusal itself is right | none planned |
