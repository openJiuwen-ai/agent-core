---
id: B_20261216_1309_responses-session-header
title: Agent runs in Responses mode never sent the session id
type: B
author: AlbertYulius
author_email: albert.yulius.ramahalim@huawei.com
modules:
  - openjiuwen/core/single_agent
  - openjiuwen/core/foundation/llm
files:
  - openjiuwen/core/single_agent/agents/react_agent.py
  - openjiuwen/core/foundation/llm/model_clients/__init__.py
  - tests/unit_tests/agent/react_agent/test_react_agent_session_header.py
designs: []
design_note: "No design covers this fix. The bug was found while working on the Responses API (issue #2898), and this fix is separate from that work."
---

# Agent runs in Responses mode never sent the session id

## Symptom and impact

The ChatGPT-login backend (`client_provider="OpenAIAccount"`) reuses its prompt cache only for
requests that carry a `session_id` header. The model clients already send that header when the
caller passes `session_id=` to `invoke()` or `stream()`, but agent runs never passed it. So every
turn of an agent run on the ChatGPT login paid for its whole prompt again, and waited for it again.

Seen live on `develop`, in two rounds of one `ReActAgent` conversation on
`gpt-5.6-luna` with a system prompt of about 1,600 tokens: neither request had the header, and
round 2 read 0 of its 2,440 input tokens from the cache. With this fix both requests carry the
header, and round 2 reads 2,422 of the 2,440 from the cache.

Affected: `ReActAgent`, and `DeepAgent`, which makes its model calls through an inner `ReActAgent`.
With an API key and `api_mode="responses"`, the clients also send the header to OpenAI's own API
hosts; whether `api.openai.com` uses it was not checked.

## Design link and current contract

No design covers this fix: the bug was found while working on the Responses API (issue #2898), and
this fix is separate from that work. No spec says which model calls carry a session id. The rules that apply are
in the code, and this fix changes neither:

- The Responses clients send the id as the `session_id` and `x-client-request-id` headers: the
  ChatGPT-login client always, the API-key client only to OpenAI's own API hosts
  (`ResponsesModelClient._forward_session_headers`).
- KV-cache affinity is off for Responses clients (`ResponsesModelClient.supports_kv_cache_affinity`
  is always False), because the affinity gateway speaks Chat Completions only.

## Root cause and fix

`ReActAgent._railed_model_call` took `session_id` for its model call only from the KV-cache
affinity hook (`KVCacheModelCallHook.build_invoke_kwargs`). The hook adds `session_id` only
when the agent turns affinity on and the model client supports it. Responses clients never support
it, so the id never reached the code that sends the header.

The `session_id` keyword means different things to different clients. A Responses client sends it
as a header. A Chat client set up for KV-cache affinity (`AscendAffinity`, or
`extensions.kv_cache.mode="affinity"`) turns it into affinity hints in the request body
(`agent_hint`). So the fix can't simply pass it on every call.

Fix: right after the hook, `ReActAgent` adds `session_id` to each model call of its agent loop when
the model uses the Responses API (`_responses_session_kwargs` in `react_agent.py`). The one line
covers `invoke()` and `stream()`, which take the same keyword arguments.

- **Which models.** The new `uses_responses_api(config)` in
  `openjiuwen.core.foundation.llm.model_clients` reads the model's config the way the built-in
  routing of `create_model_client` does. It is true for the ChatGPT login and for
  `api_mode="responses"`, OpenAI-compatible providers such as OpenRouter and DeepSeek included. The
  client still decides where the header goes, so third-party hosts get nothing new.
- **Which id.** The session's cache identity (`resolve_session_lineage`), the id that KV-cache
  affinity also uses; without a session, the context's session id. Usually that is the session id.
  - Members of an agent team share one session, so each sends its own member id.
  - A `DeepAgent`'s inner `ReActAgent` runs in the `DeepAgent`'s session and sends its id. A subagent
    has a session of its own and sends that.
  - When `invoke()` gets no session, `ReActAgent` makes one named after the input's
    `conversation_id`, or else `default_session`, and that name is sent. Runs that share
    `default_session` can lose cache hits, but can't mix up replies, because a hit needs the same
    prompt prefix.
- **Ids that can't be header values.** The id is stripped, and a blank id is not sent. A
  printable-ASCII id of at most 256 characters goes as it is. Any other id goes as `sha256-` and the
  first 32 hex digits of the SHA-256 of its UTF-8 bytes: a Chinese session name, an id with control
  characters, or a longer one. httpx refuses non-ASCII characters, line breaks and whitespace-only
  values in a header, and servers refuse very long ones, so the call would fail. Other control
  characters are hashed too, to be safe. The same id always gives the same header, so these runs
  still get cache hits.
- **Which calls.** Only the agent loop's own model calls. A rail that calls a model itself doesn't
  pass the id. Context compressors and the session-memory updater run a `ReActAgent` of their own,
  so they pass the id of their own session, which is a new throwaway one for each call
  (`<namespace>_<8 hex digits>`).

Considered and not chosen:

- Let the KV-cache hook pass the id to Responses clients. Responses clients would then have to
  report affinity support, which turns on KV-cache inference accounting and affinity calls that the
  gateway can't serve for Responses requests.
- Pass the id to every model. A Chat client set up for affinity would turn it into affinity hints,
  so Chat requests would change.
- Leave out ids that can't be header values, instead of hashing them. Those runs would get no cache
  hits, and Chinese session and member names are common.
- Decide from the client the `Model` holds, instead of from its config. That would also cover
  clients from the client registry, but `Model` keeps its client private; reading the config, as
  `create_model_client` does, needs nothing new from `Model`. The registry case is a known limit,
  below.

Behaviour changes:

- Agent runs in Responses mode send `session_id` and `x-client-request-id` to the ChatGPT backend and
  to OpenAI's own API hosts. Requests to other hosts, and Chat requests, are unchanged.
- The context compressors and the session-memory updater send these headers too, each call with a
  new throwaway id.
- Callbacks on the model-input events (`LLM_INVOKE_INPUT`, `LLM_STREAM_INPUT`) see the extra
  `session_id` keyword argument on those calls, as they already do when KV-cache affinity passes it.

## Regression evidence and scope

Candidate: this fix on `develop`; Windows 11, Python 3.11.18, httpx 0.28.1.

- New tests in `tests/unit_tests/agent/react_agent/test_react_agent_session_header.py`, 9 cases in 3
  functions. A real `ReActAgent` and the real model clients run against the shared fake model server.
  - `test_responses_run_sends_its_session_id` (4): an API-key client on `api.openai.com` in Responses
    mode, the ChatGPT login, the ChatGPT login streamed, and a team member, which sends its member id.
  - `test_session_id_that_cant_go_out_as_it_is` (4): a blank id sends no header; non-ASCII, CR/LF and
    257-character ids go as the hash.
  - `test_chat_run_gets_no_session_id` (1): a Chat client set up for affinity gets no `agent_hint`
    and no session header.
- Revert check: with the test file alone on `develop`, 7 cases fail (no header where an id is
  expected) and 2 pass. Both are guards: the blank id (no header either way) and the Chat run. Each
  part of the fix taken out in turn fails its case: without the strip, the blank case; without the
  hash, the non-ASCII, CR/LF and over-long cases; without the length limit, the over-long case;
  without the Responses-only check, the Chat guard; with the runtime session id instead of the cache
  identity, the team-member case.
- The agent, LLM, single-agent and KV-cache tests: 2083 passed, 3 skipped, 6 failed (`develop`: 2075
  passed, 3 skipped, 5 failed). The failures fail on `develop` too when run alone: timing tests in
  `test_reference_stream_watchdog.py`, where how many fail changes from run to run, and an SSL test.
- The saved request copies in update mode (`OPENJIUWEN_UPDATE_SAVED_REQUESTS=1`): 34 passed, and no
  saved copy changed.
- Wide runs, with `develop` at the same commit run alongside and failures compared by name:
  - `agent`: 410 passed, 3 skipped (`develop`: 401 passed, 3 skipped).
  - `core`: 8505 passed, 54 skipped, 22 failed, 4 errors (`develop`: 8507 passed, 54 skipped, 20
    failed, 4 errors). 23 of the 26 also fail in `develop`'s run. The other 3, timing tests and a
    lock test that fails now and then, fail on `develop` too when run alone.
  - `harness`, without the `personal_context` capacity tests, which start real worker processes, and
    one test that can hang on `develop`: 9667 passed, 153 skipped, 50 failed, the same 50 tests as
    `develop`.
- Reproduction (the issue's script, with a local server in place of the ChatGPT backend): `[None]` on
  `develop`, `['session-1']` with this fix.
- Hosts and KV-cache affinity, in throwaway tests with the fake model server:
  - An API-key Responses run sends the headers to `api.openai.com`, `eu.api.openai.com` and
    `API.OPENAI.COM`. It sends none to look-alikes (`api.openai.com.evil.test`,
    `evil.test/api.openai.com`), a custom gateway, OpenRouter, DeepSeek or DashScope, and no request
    body has an affinity field.
  - A Responses run on `api.openai.com` with `extensions.kv_cache.mode="affinity"`, in a session that
    holds a recording KV-cache runtime, sends the header and starts no inference accounting. With
    `supports_kv_cache_affinity` forced to True, the same run calls `begin_inference` and
    `end_inference`, so the check does see accounting when it happens.
- Live, two rounds of one `ReActAgent` conversation with a system prompt of about 1,600 tokens
  (16 requests):

  <table>
    <thead>
      <tr><th rowspan="2">Route</th><th rowspan="2">Code</th><th rowspan="2">Session header</th><th colspan="2">Round 1</th><th colspan="2">Round 2</th></tr>
      <tr><th>Input tokens</th><th>Cached tokens</th><th>Input tokens</th><th>Cached tokens</th></tr>
    </thead>
    <tbody>
      <tr><td>ChatGPT login, <code>gpt-5.6-luna</code></td><td><code>develop</code></td><td>not sent</td><td>2,425</td><td>0</td><td>2,440</td><td>0</td></tr>
      <tr><td>ChatGPT login, <code>gpt-5.6-luna</code></td><td>this fix</td><td>sent</td><td>2,425</td><td>0</td><td>2,440</td><td>2,422</td></tr>
      <tr><td>ChatGPT login, <code>gpt-5.6-luna</code>, Chinese session name</td><td>this fix</td><td>sent, as the hash</td><td>2,425</td><td>0</td><td>2,440</td><td>2,422</td></tr>
      <tr><td>DeepSeek, <code>deepseek-flash</code>, <code>api_mode="responses"</code></td><td><code>develop</code></td><td>not sent</td><td>2,445</td><td>0</td><td>2,454</td><td>2,304</td></tr>
      <tr><td>DeepSeek, <code>deepseek-flash</code>, <code>api_mode="responses"</code></td><td>this fix</td><td>not sent</td><td>2,445</td><td>2,304</td><td>2,454</td><td>2,304</td></tr>
      <tr><td>DeepSeek, <code>deepseek-v4-pro</code>, <code>api_mode="responses"</code></td><td><code>develop</code></td><td>not sent</td><td>2,498</td><td>0</td><td>2,507</td><td>2,432</td></tr>
      <tr><td>DeepSeek, <code>deepseek-v4-pro</code>, <code>api_mode="responses"</code></td><td>this fix</td><td>not sent</td><td>2,498</td><td>2,432</td><td>2,507</td><td>2,432</td></tr>
      <tr><td>OpenRouter, <code>openai/gpt-5.6-luna</code>, <code>api_mode="responses"</code></td><td>this fix</td><td>not sent</td><td>2,425</td><td>0</td><td>2,440</td><td>2,422</td></tr>
    </tbody>
  </table>

  DeepSeek and OpenRouter cache on their own, without the header. With this fix, DeepSeek's round 1
  reused a cache left by the `develop` runs.
- Not verified:
  - an OpenAI API key on `api.openai.com` (no key here): the header goes there, but whether that host
    uses it is unknown;
  - DashScope live (no key here); its host is in the throwaway host test;
  - `DeepAgent`, subagents and real agent teams end to end. Their ids were read from the code; the
    team-member test covers a member's session.

## Error-prevention patterns and synced docs

Pattern: **a model-call keyword argument that clients read differently goes only to the clients it
is meant for.** `session_id` is a cache header for Responses clients and affinity hints for Chat
clients set up for affinity. The agent decides from the model's routing, and the Chat guard test
fails if that check is taken out. This is the only case so far, and no spec covers the session-id
contract, so the rule lives in this record, the guard test and the docstring of
`_responses_session_kwargs`. No AGENTS or spec file changes.

Docs: the Connect to LLM guide (en and zh) says that agent runs on the ChatGPT login send the
session's cache identity as the `session_id` header, that an id that can't go out as it is goes as a
hash, and that in API-key Responses mode only OpenAI's own API hosts get it.

## Follow-ups and known limits

- `prompt_cache_key`: on `api.openai.com` the documented way to send requests to the same prompt
  cache is the `prompt_cache_key` body field, not the `session_id` header. Sending the same id there
  would give API-key runs the same benefit. Not done, because there was no OpenAI API key here to
  check it live.
- Context compressors and the session-memory updater send a new id with each call, so successive
  compressions of one agent share no cache. KV-cache affinity already has a stable compressor id
  (`context_compressor_cache_identity`) that could be reused.
- A Responses client that `create_model_client` takes from the client registry under a provider name
  of its own gets no id, because `uses_responses_api` follows only the built-in routing.
