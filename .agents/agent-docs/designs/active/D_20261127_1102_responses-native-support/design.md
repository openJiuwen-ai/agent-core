---
id: D-20261127-1102-responses-native-support
title: Native Responses API support in agent-core (issue 2898)
slug: responses-native-support
status: in-development
stage: active
author: AlbertYulius
author_email: albert.yulius.ramahalim@huawei.com
reviewers: ["@yutao"]
created: 2026-11-27
updated: 2026-12-09
approved-date: 2026-12-04
domain: core
modules: [core/foundation/llm, core/single_agent, core/context_engine, core/session, harness, harness_protocol, harness_providers]
tags: [responses-api, llm, reasoning, tools, multimodal, streaming, deepseek, glm, kimi, qwen, openrouter]
scope: "Native Responses API support for issue #2898 (GitCode #2374): a separate ResponsesModelClient chosen by one mode setting, Chat-only settings translated or dropped, reasoning sent back across tool steps, tools added mid-task, non-text tool output (images, PDFs, audio, video), typed stream updates with stop and retry, and the test plan. Chat Completions stays the default and keeps its behaviour."
related: []
type: D
files: []
path_date: '2026-11-27'
path_date_note: 原稿 created 字段。
path_time: '11:02'
path_time_note: 原稿稳定 ID 与原目录均含 20261127-1102。
path_topic: responses-native-support
legacy_path: .agents/agent-docs/designs/active/D-20261127-1102-responses-native-support/design.md
legacy_revision: ca2b95f6fc5c02a20d334d804071cdc5bc1d43b9
legacy_blob: b916176e37b3e4d84ce89e7fcf9fb400dfa398ac
---

# Native Responses API support in agent-core (issue 2898)

## 1. Purpose and how to read this

agent-core talks to most models through the OpenAI **Chat Completions** protocol. Issue #2898 (GitCode #2374) asks for native support of the newer **Responses** protocol, so that models such as DeepSeek, GLM, Kimi and Qwen can use abilities that Chat Completions holds back. This document is the single design for all six features of that issue (F1–F6).

Code facts were checked on `develop` at `614219844` (27 Nov 2026). Provider facts carry a source link and a read date, or are marked **not documented**.

## 2. Background, goals and scope

### 2.1 Background and problem

**What the issue asks.** Newer models such as DeepSeek, GLM and Kimi are becoming agents in their own right, and Chat Completions holds them back in four ways:

| Problem named in issue #2898 | What agent-core should do | Feature |
| --- | --- | --- |
| Every tool must be listed up front, on every request | Add tools while a task is running | F3 |
| The model's reasoning is easily lost between turns | Send the reasoning back at every tool step | F2 |
| Tool results can only be text | Let tools return images, PDFs, audio and video | F4 |
| Streaming only shows text arriving | Report what the model is doing, and let the agent step in | F5 |

F1 (a separate Responses connector, chosen from the model settings, passing provider fields through) is the base for all four. F6 is the test plan.

**What exists today.** Responses mode already exists, as a branch inside the Chat connector:

- `OpenAIModelClient._uses_responses_api()` (`openjiuwen/core/foundation/llm/model_clients/openai_model_client.py`) decides the mode, and `invoke` and `stream` branch on it. About 350 lines of Responses code live inside the Chat client.
- The ChatGPT-login client (`openai_account_model_client.py`) repeats the request builder, invoke and stream code with different defaults.
- Part 1 of this work fixed 12 bugs, so that the same request gives the same result in both modes. All 11 PRs addressing these bugs are merged: #2513, #2535, #2893, #2892, #2708 and #2895, #2970, #2954, #2922, #2930 and #2936.

**What is still missing** (details in section 5):

- **F1: a separate Responses connector.** Eight defects need to be fixed:
  - Several places that build a model can't pass the mode setting at all.
  - `init_model(api_mode=...)` even sends `api_mode` to the provider as a request field, and the model stays on Chat.
  - The address is wrong when the base URL ends in `/chat/completions`.
  - `Authorization: Bearer EMPTY` is sent when no key is set.
  - agent-core's session id is sent to every host.
  - Ready-made Responses items, and image or file parts, are dropped.
  - A new network connection is opened on every call and never closed.
  - Chat-only settings go straight into the request: OpenAI refuses them, and other providers silently ignore them.
- **F2: reasoning sent back.** Reasoning is never sent back in Responses mode: the request builder drops `reasoning_content` and emits no reasoning items.
- **F3: tools added mid-task.** New tools rewrite the tool list at the top of the request, so the provider re-reads the whole conversation at full price. Tools added by code reach every session that shares the agent instance.
- **F4: non-text tool output.** A tool result is text only. Pictures arrive in a separate message after all the results, without a link to the tool call that made them. PDFs, audio and video are dropped silently in user messages. Also, browser screenshots reach the model only as a text placeholder, in either mode.
- **F5: live stream updates.** Streamed replies are read incompletely. Two tool calls written at once get mixed up; text sent only at the end of an item is lost; reasoning summary parts run together. A stream that ends without its closing event counts as a finished answer. Callers get only text and reasoning pieces.

### 2.2 Goals and key scenarios

| Scenario | Today | After this work |
| --- | --- | --- |
| A model is configured with `api_mode="responses"` | Handled by a branch of the Chat client | Handled by `ResponsesModelClient`; same requests as before the move |
| `api_mode` is not set | Chat | Chat (unchanged) |
| `init_model(..., api_mode="responses")`, or the CLI, or a browser agent | The setting can't be passed, or is sent to the provider as a stray field | The model uses Responses mode |
| "Thinking off" on DeepSeek, Qwen or GLM in Responses mode | The model keeps thinking (and bills for it) | `reasoning.effort: "none"` turns it off |
| Symphony's planning steps on an OpenAI model in Responses mode | `400 Unknown parameter: 'thinking'` | Succeeds, with the setting translated |
| A three-step tool loop on a reasoning model | The model re-thinks from scratch each step | Each step's reasoning is sent back before its tool calls |
| A tool is added mid-task on OpenAI | The provider re-reads the whole conversation | The tool is announced in place; the cached start of the request is reused |
| A tool returns a screenshot | Picture in a separate message after all results; browser screenshots lost entirely | Picture inside its own tool result where supported, otherwise today's layout; browser screenshots arrive |
| A tool or user message carries a PDF | Dropped silently in Responses mode | Sent natively where accepted, otherwise as extracted text |
| The connection drops mid-answer | Treated as a finished (possibly half-written) answer | Recognised; retried up to N times; callers told the answer restarted |
| A caller wants to follow the model live | Text and reasoning pieces only | Typed updates, when asked for |

### 2.3 Scope and non-goals

**In scope.** Six features:

| # | Feature | What it means for users | Details |
| --- | --- | --- | --- |
| F1 | A separate Responses connector | A new `ResponsesModelClient` beside the unchanged Chat connector, chosen by one mode setting wherever a model is built; unset means Chat. Provider-specific fields pass through, and settings that only Chat understands are translated or dropped | 5.3 |
| F2 | Reasoning sent back | The model gets its earlier reasoning back at every tool step, instead of starting its thinking from scratch | 5.4 |
| F3 | Tools added mid-task | New tools can appear while a task runs, announced in place where the provider supports it; code can add tools to one running task | 5.5 |
| F4 | Non-text tool output | Tools can hand images, PDFs, audio and video to the model, with a fallback where a provider can't take them; user messages stop dropping these silently | 5.6 |
| F5 | Live stream updates | Streams are read completely; broken streams are recognised and retried; callers can follow typed updates, and the agent can stop an answer partway | 5.7 |
| F6 | Testing | Fast checks with fake model servers and a Chat safety net, live checks per provider, and the existing browser tests in Responses mode | 8 |

These cover OpenAI, OpenRouter, DeepSeek, Kimi, GLM and Qwen (DashScope), in both API-key and ChatGPT-login Responses mode.

Self-hosted vLLM and SGLang get their own rows in the per-provider rules table (section 5.2), which turn on only what they are known to support; everything else behaves as today.

**Not in scope:**

- Model groups (IntelliRouter). They stay on Chat and log a warning. Responses support for the external `intelli_router` package is a separate later item.
- An automatic choice of protocol (D-02).
- Letting the server keep the conversation (`store` with `previous_response_id`). Every request sends the full history.
- Resuming a cut stream from where it stopped (D-11).
- Responses-mode logprobs, and online RL training in Responses mode (it needs token ids, which only vLLM's Chat endpoint returns).
- Typed stream updates in Chat mode. Kimi's Chat-only way of adding tools mid-conversation. OpenAI's hosted tool search. Narrowing tools with `allowed_tools` in plan mode.
- The legacy ReAct agent (`core/single_agent/legacy/react_agent.py`). It rebuilds replies without metadata or reasoning, so reasoning replay won't work there.
- Volcengine Ark, Azure OpenAI, Ollama and LM Studio: best effort only.

### 2.4 Terms used in this document

| Term | Meaning |
| --- | --- |
| Chat Completions ("Chat") | The protocol agent-core uses today: `POST /chat/completions` with a list of `messages`. |
| Responses API ("Responses") | The newer OpenAI-style protocol: `POST /responses` with a list of typed **items** under `input`. Several providers now offer their own copy of it. |
| Item | One typed entry in a Responses request or reply, for example a `message`, a `reasoning` item, a `function_call` (the model asks to run a tool) or a `function_call_output` (the tool's result). |
| Readable reasoning | The model's thinking before it answers, as plain text. DeepSeek, Kimi and GLM return it this way. |
| Sealed reasoning | An encrypted copy of the model's thinking (`encrypted_content`). Only the same provider and model can read it back. OpenAI and OpenRouter return it this way. |
| Reasoning summary | A short readable version of sealed reasoning, returned when asked for (`reasoning.summary`). |
| Tool step | One round where the model calls a tool, agent-core runs it and sends the result back. A task usually has several. |
| Stream event | One message in a streamed reply, such as `response.output_text.delta` or `response.completed`. |
| Rules table | A new table of what each provider accepts (reasoning shape, tool announcements, images and files in tool results, image limits), attached to agent-core's existing per-provider endpoint profiles. Class name `ResponsesEndpointRules`. Section 5.2. |
| Options block | A new place in the model settings, `ModelClientConfig.extensions.responses`, for this work's per-model switches, such as turning reasoning replay off. Section 5.2. |
| Request plan | A small object worked out once per request from the rules table, the options block and the target model. The request builder reads it instead of a growing list of options. Section 5.2. |
| Saved reply items | An exact copy of the items the model returned, stored with each reply under one versioned metadata key, `responses_items`. The next request rebuilds its item list from it. Section 5.2. |

## 3. Constraints, assumptions and open items

**Constraints:**

- Chat stays the default. A model uses Responses only when its configuration says so.
- Chat requests must not change, except for the few listed and tested changes in section 7.
- Multi-provider: OpenAI, OpenRouter, DeepSeek, Kimi, GLM and Qwen (DashScope) must all work. Where a provider lacks an ability, agent-core falls back to today's behaviour instead of failing.
- Reuse what exists: the per-model refusal retry (`RequestParameterFallback`), the reasoning planner (`resolve_reasoning_plan`), endpoint profiles, and the existing tool-search rail.

**Assumptions:**

- A-1: Providers behave as their documentation says (section 5.9). Where one doesn't, the one-retry fallbacks in section 5.8 keep requests working.

**Open items (need an answer or an owner):**

| # | Question | Suggested answer | Blocks |
| --- | --- | --- | --- |
| O-1 | On OpenAI, a reasoning item can't be sent back without its sealed copy. Where does the readable summary go after a model switch? | As a short assistant text message, placed before the tool calls and marked as earlier reasoning. | PR 8 |
| O-2 | What is N for broken-stream retries, and should a drop while tool-call arguments are being written count the same as a drop during text? | N = 2 by default, with backoff; yes, count both the same | PR 15 |

## 4. Overall approach and decisions

### 4.1 Overview

Responses mode gets its own connector, `ResponsesModelClient`, beside the unchanged Chat connector. The connector is chosen from the model's configuration; when nothing is set, Chat is used. Every Responses request is built from three shared pieces, created once and reused by every feature:

- a **provider rules table** (what each provider accepts: reasoning shape, tool announcements, images in tool results, file types, image limits);
- one **options block** in the model settings for the new per-model switches (for example "send reasoning back: off");
- a **request plan**, worked out once per request from the two above and read by the request builder.

On the way back, the stream reader saves an exact copy of every item the model returned with the reply, under one versioned metadata key. The next request rebuilds the typed item list from the stored messages and those saved copies.

```mermaid
flowchart LR
    Caller["Agent, CLI or outside app"] --> Model["Model<br/>(core/foundation/llm/model.py)"]
    Model -->|"mode unset or chat"| Chat["OpenAIModelClient<br/>Chat, unchanged"]
    Model -->|"mode = responses, API key"| RC["ResponsesModelClient<br/>(new)"]
    Model -->|"ChatGPT login"| Acc["OpenAIAccountModelClient<br/>(thin subclass of the new client)"]
    RC --> Plan["Request plan<br/>(once per request)"]
    Acc --> Plan
    Rules["Provider rules table"] --> Plan
    Opts["Options block<br/>extensions.responses"] --> Plan
    Plan --> Build["Request builder<br/>items, reasoning, tools, images, files"]
    Build --> Transport["Responses transport<br/>shared connection"]
    Transport <--> Provider["Provider /responses"]
    Transport --> Reader["Stream reader<br/>+ per-item collector"]
    Reader --> Reply["Reply message<br/>+ saved original items"]
    Reader -.->|"only if asked"| Events["Typed stream updates"]
    Reply -.->|"next request"| Build
```

Solid arrows are calls in one request. Dotted arrows are optional output, or data that feeds the next request.

The work ships as 18 PRs in 5 phases. The full table and the dependency graph are in section 6.1.

1. **Separate connector** (PRs 1–4): the Chat safety net, two bug fixes, then the move to `ResponsesModelClient`.
2. **Shared building blocks** (PRs 5–7): complete stream reading, provider settings, and saving the model's reply items.
3. **The four abilities** (PRs 8–13): reasoning back, tools mid-task, the browser screenshot fix, tool images and files, typed stream updates.
4. **Agent and settings** (PRs 14–17): the mode setting everywhere, agent updates and stop, tool search, outside apps.
5. **Prove it** (PR 18): the live matrix and the existing browser tests in Responses mode.

### 4.2 Key decisions

#### D-01 Build the connector by moving today's code and folding in the ChatGPT-login client

The issue asks for a Responses connector that is separate from the Chat path. How to build it is the choice:

- **Choice.**
  1. Move the existing API-key Responses code out of `OpenAIModelClient` into the new class, first without changing a single request, rather than writing a new connector from scratch.
  2. Fold the ChatGPT-login client in as a thin subclass, rather than keeping it as a second copy. This is a separate commit that can be dropped if review finds a login risk.
  3. Keep direct use of `OpenAIModelClient` in Responses mode working, through a deprecated hand-off that warns once.
  4. Name the class `ResponsesModelClient`, following the repo's naming; it is the issue's "ResponsesAdapter".
- **Why.** About 350 lines of Responses code sit inside the Chat client today, carrying the 12 Part 1 bug fixes, and the ChatGPT-login client repeats most of them. Moving the code keeps those fixes. Doing it once, before any feature edits it, means each feature changes one class.
- **Cost.** One large move PR.
- **Where.** Section 5.3, roadmap PR 4.

#### D-02 One mode setting wherever a model is built; no "auto"

- **Choice.** The existing `api_mode` setting becomes reachable from every place a model is built: `init_model`, the ReAct agent's model setup, the CLI, and the browser runtime's worker. Left unset, it means Chat. There is no automatic choice.
- **Why.** An unset value that silently switched protocol would break the rule that the two protocols don't interfere.
- **Cost.** Users must opt in per model.
- **Where.** Section 5.3, roadmap PR 14.

#### D-03 Chat-only settings are translated, tried, or never sent

- **Choice.** In Responses mode, old "thinking" switches become `reasoning.effort`. `max_completion_tokens` becomes `max_output_tokens`. agent-core's internal cache-routing fields are never sent. Other Chat-only settings (`seed`, `n`, `logprobs`, penalties, `logit_bias`, …) are sent, and dropped for that model after the provider refuses one, using the existing one-retry mechanism.
- **Why.** OpenAI refuses unknown fields; other providers ignore them silently. A refusal-driven drop keeps fields where they work (self-hosted vLLM applies `seed` and penalties) and costs one request where they don't.
- **Where.** Section 5.3.4, roadmap PR 6.

#### D-04 "Thinking off" sends `reasoning.effort: "none"`

- **Choice.** When reasoning is turned off, Responses mode sends `reasoning: {effort: "none"}`. Models that the capability table says can never stop thinking get nothing. If a provider still refuses `"none"`, the request is retried once without `reasoning`, and that model is remembered.
- **Why.** Leaving `reasoning` out means "provider default", which is thinking **on** for DeepSeek, Qwen and GLM. Callers that turn reasoning off to save cost still pay for it today.
- **Cost.** One extra request per refusing model per model client.
- **Where.** Section 5.3.4, roadmap PR 6.

#### D-05 KV-cache affinity is switched off in Responses mode

- **Choice.** If KV-cache affinity is configured on a Responses model, agent-core logs one warning and treats the model as not supporting affinity. No affinity fields reach the request.
- **Why.** The affinity gateway speaks Chat only. Today the setting is silently not applied, and its fields make OpenAI refuse the request.
- **Where.** Section 5.3.4, roadmap PR 6.

#### D-06 Keep the message list; save the original items; rebuild per request

- **Choice.** The stored conversation stays a list of agent-core messages. Each assistant reply also carries an exact copy of the items the model returned, under one versioned metadata key. For each request, the request builder rebuilds the typed item list from the messages and those copies.
- **Why.** Replacing the stored list itself would touch context checks, two sets of compressors and offloaders, four token counters, cancel cleanup, checkpoints, the session history store, persistent-agent records and trace export. The saved copy is exact, so a full switch stays possible later with nothing lost.
- **Where.** Section 5.2, roadmap PR 7.

#### D-07 One rules table, one options block, one request plan

- **Choice.** All per-provider facts live in one table (`ResponsesEndpointRules`, attached to the existing endpoint profiles). All new per-model switches live in one block, `ModelClientConfig.extensions.responses`. The request builder reads one request-plan object instead of a growing list of keyword options. All three arrive in roadmap PR 7, with no change in behaviour; each later feature adds its own fields.
- **Why.** F2 to F5 all need per-provider facts and per-model switches. If each feature added its own, the facts would be spread over several places and the switches would come in several styles. One of each keeps the public API consistent and lets features be built side by side.
- **Where.** Section 5.2.

#### D-08 Reasoning goes back for all earlier turns, sealed copies only to the same model

- **Choice.**
  - Reasoning is sent back by default for every earlier turn, not only the current tool loop, with one off switch. Each piece goes just before the tool calls it led to.
  - Sealed reasoning (OpenAI, OpenRouter) goes back only to the same provider and model. After a model switch, its readable summary is sent as plain text instead, so the API-key client asks for `reasoning.summary` alongside the sealed copy.
  - DeepSeek, Kimi and GLM get their readable reasoning back as text.
  - Reasoning that is sent back counts toward the context budget.
- **Why.** Chat mode already sends reasoning back for every earlier tool-call turn; Responses mode currently sends none. A sealed copy is only readable by the model that made it.
- **Cost.** More input tokens on long sessions than Responses mode sends today, as Chat mode already does; sealed reasoning can't cross providers. On OpenAI, earlier turns' reasoning is used only by models that support `reasoning.context: "all_turns"` (5.9).
- **Where.** Section 5.4, roadmap PR 8.

#### D-09 Announce new tools only where documented; code-added tools stay in one session

- **Choice.**
  - A tool added mid-task is announced at the point it appears only where the provider documents it (OpenAI and Kimi, plus the ChatGPT-login backend, which OpenAI's own Codex client uses this way). The start of the request then stays the same, so the provider can reuse its cache. Everyone else gets today's full tool list.
  - Tool search keeps today's "relay" behaviour by default, with an option to let the model call a found tool by its own name.
  - Code (a rail or an outside app) adds tools to one running task for that session only, not to the whole agent.
- **Why.** DeepSeek and GLM have no way to announce a tool added by code mid-task, and DeepSeek would silently drop the announcement. DeepSeek's own way, a client-run `tool_search` on deepseek-flash, loads tools only in answer to the model's search call (5.9). The agent-wide way of adding tools reaches every session that shares the agent.
- **Where.** Section 5.5, roadmap PRs 9 and 16.

#### D-10 Each file type goes natively where documented, with a fixed fallback elsewhere

- **Choice.**
  - Images, PDFs, audio and video go inside the tool result where the provider documents it.
  - Elsewhere each type has one fixed fallback: today's separate picture message for images, extracted text for PDFs, and a clear note for audio and video.
  - User messages, which drop these parts silently in Responses mode today, follow the same rules.
  - Images are checked against each provider's limits before sending.
- **Why.** Providers differ a lot (section 5.9), and nothing should be dropped without the model being told.
- **Where.** Section 5.6, roadmap PRs 10, 11 and 12.

#### D-11 Broken streams are retried from the start, not resumed

- **Choice.** A stream that is cut off, dropped or garbled is recognised as an error. The model call is retried up to N times (a setting), because poor connections are common. A partly shown answer is discarded, and callers are told the answer restarted. There is no resume from the point of the cut.
- **Why.** Today a stream that ends without its closing event counts as a finished answer, so a half-written tool call can run. Only OpenAI's background mode and self-hosted vLLM can resume a cut stream, so elsewhere "recovery" means retrying.
- **Where.** Section 5.7, roadmap PRs 5 and 15.

#### D-12 Live updates and stopping partway are off by default

- **Choice.**
  - Typed updates (started, thinking, writing a tool call, filling in its arguments, writing the answer, finished, failed) are sent to callers that ask for them; everyone else gets today's output unchanged. The agent passes them on.
  - A rail, or a new user instruction, may stop an answer partway, only when that setting is on.
  - Outside apps ask for updates through a new optional harness-protocol switch.
- **Why.** Callers and outside apps that don't ask see exactly today's output.
- **Where.** Section 5.7, roadmap PRs 13, 15 and 17.

### 4.3 Alternatives not chosen

| Candidate | What it would do | Why not | Revisit when |
| --- | --- | --- | --- |
| R-01 / D-01: write a new connector from scratch next to today's code | A clean start | Two Responses code paths until the old one is removed, and the 12 Part 1 bug fixes would have to be redone in the new one | — |
| R-02 / D-01: keep the ChatGPT-login client as its own copy | No risk to the login flow | Every later feature (F2, F3, F4 and the Chat-only settings) would patch two classes | The fold-in turns out to be risky for ChatGPT sign-in. It's a separate commit, so PR 4 can ship without it; later PRs then patch both classes until a follow-up PR folds it in |
| R-03 / D-02: an `"auto"` mode | Pick Responses automatically for tested providers | It would switch protocol for users who never asked for Responses, so the two protocols would no longer stay apart. It would also need a tested list of providers and models, kept up to date | Responses is proven on every provider |
| R-04 / D-03: always remove Chat-only settings | No refusal round trip | Breaks self-hosted vLLM, where `seed`, `stop` and penalties work | — |
| R-05 / D-06: replace the stored list with a typed item list | What the issue literally says | Touches about ten storage and compression parts, several very large PRs; the saved copy gives the same result per request | A feature needs items that the message list can't hold |
| R-06 / D-06: let the server keep the conversation (`store` + `previous_response_id`) | Send only the new turn | Works only on OpenAI, GLM and Qwen; OpenRouter refuses it; sending the full history works everywhere | Later option, per provider |
| R-07 / D-08: drop sealed reasoning after a model switch | Simpler | Loses the reasoning entirely; the summary keeps its meaning | — |
| R-08 / D-09: add code-driven tools with the agent-wide `add_ability` | Exists today | One agent instance is shared by its sessions, so the tool leaks into every running session | — |
| R-09 / D-11: no retry once output was shown | No repeated text | Most broken streams are short network problems that a retry fixes; failing instead would end the user's task. The repeated text is handled: the partial answer is discarded and never stored, and callers are told the answer restarted | — |
| R-10 / D-11: resume a cut stream from where it stopped | No repeated work | Only OpenAI background mode and vLLM can do it | A provider we target adds resume |
| R-11 / section 8: a new local Browser Use test website | Stronger end-to-end proof | It is extra code to build and maintain. The existing browser tests already run the browser agent end to end, and the visual part is covered by V-08 and V-09 (section 4.4) | — |

### 4.4 Where this design differs from the issue

- **Storage.** The issue says to turn the linear message list into a typed item sequence. We keep the stored list and build the typed sequence for every request (D-06). The saved copy is exact, so the full switch stays possible later.
- **"Without loss".** Sealed reasoning can only go back to the same provider and model. After a model switch only its summary goes back, as plain text. Reasoning whose tool calls were removed by compression is dropped with it.
- **Tools mid-task.** DeepSeek and GLM can't announce a tool added by code mid-task, so they get no cost saving. Adding tools still works for them. DeepSeek documents in-place loading only for tools the model finds by its own search, on deepseek-flash (5.5).
- **Automatic routing.** The issue says the protocol is chosen from the model configuration. We read it from one explicit setting, with no automatic choice (D-02).
- **Browser Use acceptance.** The issue asks for end-to-end acceptance through a complete, visual Browser Use task. We split it in two: the existing browser system tests run in Responses mode and prove the browser agent works end to end, but they only read a page title and take no screenshot. The visual part is checked separately, by the "look and act" check (V-08) and the browser screenshot check (V-09). No new test website is built.
- **Chat mode is not completely untouched.** The browser screenshot fix makes screenshots reach vision models in Chat mode too. A few shared stream helpers change. Each change is listed in section 7 and tested.

## 5. Detailed design

In this section, `llm/` is short for `openjiuwen/core/foundation/llm/`, and `responses_utils.py` means `llm/utils/responses_utils.py`.

### 5.1 Module responsibilities and key invariants

**Who does what.**

- **The factory** (`llm/model_clients/__init__.py`) picks the connector from `api_mode`: `OpenAIModelClient` for Chat, `ResponsesModelClient` (or its ChatGPT-login subclass) for Responses.
- **`ResponsesModelClient`** owns everything specific to Responses. It works out the request plan from the rules table and the options block, builds and sends the request, reads the stream, and saves the reply items.
- **ReActAgent** (`core/single_agent/agents/react_agent.py`) runs the agent loop. It keeps the stored message list, links tool images to their calls, passes typed updates on, and carries out a request to stop an answer partway.
- **Rails** decide policy around the loop. The anomaly-detection rail decides whether a broken stream is retried; the tool-search rail offers found tools and code-added tools, per session.
- **The context engine** (`core/context_engine/`) counts tokens, including replayed reasoning, and compresses the history without losing saved reply items.
- **The harness** (native and native_v2) turns typed updates into protocol item events for outside apps that ask for them.
- **The Chat path** keeps its current behaviour.

**Invariants kept by every PR.**

- With `api_mode` unset or `chat_completions`, the request body, address and non-secret headers equal the copies saved by PR 1, except for the changes listed in section 7 (checked by V-01).
- With every new switch at its default, a Responses request differs from today's only by the request-setup fixes (5.3.2) and the Chat-only settings rules (5.3.4) (checked by V-02 to V-04).
- No agent-core internal field (`api_mode`, `context_window`, KV-cache affinity fields, `stream_events`, saved reply items) appears in any request body (checked by V-03 and V-04).
- Sealed reasoning is sent only to the provider and model that produced it (checked by V-06).

### 5.2 Shared building blocks (roadmap PR 7)

F2–F5 all need the same few things. They are built once, in PR 7, with no change in behaviour; each later PR adds its own fields.

**Saved reply items.** One metadata key on `AssistantMessage`, `responses_items`, holds:

```python
{
    "version": 1,
    "origin": {"provider": "openai", "host": "api.openai.com", "model": "gpt-5.x"},
    "reasoning_tokens": 812,
    "items": [
        {"type": "reasoning", "id": "rs_…", "summary": [...], "encrypted_content": "…"},
        {"type": "function_call", "call_id": "call_1", "name": "search", "status": "completed"},
    ],
}
```

- Each saved item keeps only what the message doesn't already store, so nothing is saved twice. Reasoning items, and item types agent-core doesn't know, are kept whole. Message items keep only `role`, `status` and `phase`; their text is the message's `content`. Function-call items keep only `call_id`, `name` and `status`; their arguments are in the message's `tool_calls`, and their item id is in `ToolCall.response_item_id`.

- It is filled by one per-item collector in `ResponsesStreamParser` (`responses_utils.py`), built on PR 5's stream fixes. On a finished response, the final `response.output` list wins over what was collected. A stream with no closing event saves nothing.
- It must survive everything that stores messages. A nested metadata value already survives the pickle checkpointer (`core/session/checkpointer/persistence.py`), the session history codec (`core/session/vcs/codec.py`) and the persistent-agent record (`harness/persistent_agent/schema/session_record.py`). Offloaders copy every field (`core/context_engine/processor/offloader/message_offloader.py`, `message_summary_offloader.py`, `processor/forked/offloader/message_offloader.py`).
- Two places drop it today and must be fixed in PR 7:
  - `message_from_stream_chunk` (`responses_utils.py`) drops `metadata` and `provider_content`.
  - ReActAgent's stream path rebuilds the reply and keeps `metadata` but drops `response_id`, `provider_metadata` and `provider_content` (`core/single_agent/agents/react_agent.py`), and again when storing it.
- `AssistantMessageChunk.__add__` keeps only the last non-empty `metadata` (`llm/schema/message_chunk.py`), so two writers can overwrite each other. A small `merge_reply_metadata` helper merges by key, and only the final chunk carries metadata.
- In Chat mode, a history of plain dicts is sent unchanged (`llm/model_clients/base_model_client.py`). A guard removes the key there, so it never reaches a Chat provider.
- Success logs write the whole response today (`openai_model_client.py`, `openai_account_model_client.py`). They drop the key. Saved sessions keep the items whole, because replay needs them. Exported traces and trajectories show only a short summary (item types and count); a full export can be an opt-in later.

**Provider rules table.** `ResponsesEndpointRules`, attached to the existing `EndpointProfile` (`llm/utils/endpoint_profiles.py`), with one resolver and one public provider-key helper (wrapping today's private `reasoning._provider_key`). There is one written rule for what counts as an OpenAI host: today one check is a plain substring test (`openai_model_client.py`). Rows: `openai`, `chatgpt` (login backend), `openrouter`, `deepseek`, `moonshot`, `zhipu`, `dashscope`, `vllm`, `sglang` and a default that keeps today's behaviour. Fields arrive with the PR that reads them:

| Field | Meaning | PR |
| --- | --- | --- |
| `reasoning_replay` | Which reasoning shape goes back (sealed, readable text, none) | 8 |
| `request_reasoning_items` | Whether to send `include`, `reasoning.summary` and `reasoning.context` | 8 |
| `announces_tools` | Whether tools added mid-task can be announced in place | 9 |
| `tool_result_images` | Whether images go inside the tool result | 11 |
| `image_limits` | Size, pixel and format limits | 11 |
| `images_need_data_url` | Kimi takes only base64 images | 11 |
| `tool_result_files`, `user_files`, `audio`, `video` | Which file types are accepted where | 12 |

**Options block.** `ModelClientConfig.extensions.responses`: one place for the new per-model switches (`reasoning_replay`, `announce_tools`, `tool_image_placement`). The existing `LLMExtensionsConfig` (`llm/schema/config.py`) ignores unknown keys silently; the new block validates its keys.

**Request plan.** A small frozen object, resolved once per request from the rules table, the options block and the target model. It is passed to `convert_messages` and `build_request_body`. With no plan, both behave exactly as today.

### 5.3 F1: a separate Responses connector

#### 5.3.1 Today

- **Choosing the client.** The factory (`llm/model_clients/__init__.py`) sends `api_mode="anthropic_messages"` to `AnthropicModelClient`, ChatGPT login to `OpenAIAccountModelClient`, and everything else to `OpenAIModelClient`. A config with an Anthropic provider and `api_mode="responses"` silently gets the Anthropic client.
- **Mode values.** `LLMApiMode` (`llm/schema/config.py`) has `chat_completions`, `responses` and `anthropic_messages`. `ModelClientConfig.api_mode` defaults to None, which means Chat.
- **Places that can't pass the mode:**
  - `init_model` (`llm/model.py`): `api_mode` lands in the request extras, so the client stays Chat and the request body gets an `api_mode` field.
  - `ReActAgentConfig.configure_model_client` (`react_agent.py`).
  - The CLI (`harness/cli/agent/config.py`).
  - Three older `model_info` builders (`llm_controller.py`, `workflow_event_handler.py`, `controller/legacy/utils.py`).
  - The browser runtime worker, rebuilt from provider, key, base and model name only: `harness/subagents/browser_agent.py` → `playwright_runtime/runtime.py` → `service.py` → `playwright_runtime/agents.py`.
- **Requests set up differently from Chat:**
  - **Address.** `/responses` is appended to the base (`llm/utils/responses_transport.py`), so a base ending in `/chat/completions` becomes `…/chat/completions/responses`. Chat strips that suffix (`openai_model_client.py`).
  - **Login header.** With no key, `Authorization: Bearer EMPTY` is sent (`_resolved_api_key_for_config` in `openai_model_client.py`, `build_headers` in `responses_utils.py`); Chat leaves the header out.
  - **Session headers.** `session_id` and `x-client-request-id` go to every host (`openai_model_client.py`).
  - **Ready-made items.** A ready-made Responses item passed as a dict (`reasoning`, `function_call`, `function_call_output`) becomes an empty user message (`convert_messages` in `responses_utils.py`).
  - **Native parts.** `input_image` and `input_file` parts are dropped (`_user_content_parts` in `responses_utils.py`).
  - **Tools.** Tools that aren't functions (`web_search`, `mcp`, …) raise "Unsupported tool schema", and extra keys such as `defer_loading` are lost (`_tool_definition` in `responses_utils.py`).
- **Connection leak.** Each call builds a new transport and HTTP client and never closes it. Chat keeps one shared client per connection and closes it with `aclose()` / `aclose_connections()` (`openai_model_client.py`).

#### 5.3.2 Bug fixes first (PRs 2 and 3)

- **PR 2:**
  - Strip `/chat/completions`, and never add `/responses` twice.
  - Send no `Authorization` header when there is no key.
  - Send session headers only to `api.openai.com` and the ChatGPT-login backend (which uses them).
  - Copy ready-made items and `input_*` parts unchanged, in their original order.
- **PR 3:**
  - One shared HTTP client per connection identity (key, base, TLS settings), with the timeout applied per request.
  - `aclose()` and `aclose_connections()` close it too.
  - A test fixture clears the cache between tests.
  - Close the provider stream as soon as a reader stops: today `Model.stream` closes it only on its own timeout path (`llm/model.py`), and ReActAgent iterates without `aclosing` (`react_agent.py`).

#### 5.3.3 The connector (PR 4)

- New `llm/model_clients/responses_model_client.py` with `ResponsesModelClient`, holding the Responses code and its retry setup now in `openai_model_client.py`, with method names unchanged. Shared helpers go to `llm/utils/provider_utils.py`.
- DashScope image, speech and video generation moves into a shared helper first, with unit tests written before the move, because only a system test covers it today.
- The factory returns `ResponsesModelClient` for API-key OpenAI-compatible configs with `api_mode="responses"`. For Anthropic or IntelliRouter with `api_mode="responses"`, it logs a warning instead of silently ignoring the setting.
- `OpenAIModelClient` used directly in Responses mode hands off to the new class and warns once.
- The ChatGPT-login client becomes a subclass with three hooks: access token, request defaults, session-header switch. Its 401/403 refresh-and-retry (`openai_account_model_client.py`) stays as it is. About 250 duplicated lines go.
- Pass condition: no request changes against the PR 1 copies; `responses_model_client.py` neither imports nor builds `OpenAIModelClient`.

#### 5.3.4 Settings that only Chat understands (PR 6)

Today every `ModelRequestConfig` extra and leftover keyword lands at the root of the Responses body (`_build_responses_request_body` in `openai_model_client.py`, `build_request_body` in `responses_utils.py`), after the standard keys, so an extra can even overwrite `reasoning`. The older reasoning planner (`llm/reasoning.py`) converts nothing when no `ReasoningConfig` is set. A live check on 24 Nov (OpenRouter) showed:

- OpenAI models refuse `seed`, `n`, `logprobs`, `logit_bias`, `thinking`, `enable_thinking`, `chat_template_kwargs` and the affinity fields with `400 Unknown parameter`.
- DeepSeek and Qwen models accept them with no effect.
- A raw `reasoning_effort` is accepted and ignored by all three.

| Setting (top level or inside `extra_body`) | Who sends it today | Responses mode after PR 6 |
| --- | --- | --- |
| `reasoning_effort: X` | `init_model(reasoning_effort=…)`; reward models | `reasoning.effort: X`; `"off"` / `"none"` → thinking off (below) |
| `thinking: {type: "disabled"}` | Symphony planning (`symphony/orchestration/model.py`); image probe; reward models | Thinking off |
| `thinking: {type: "enabled" \| "adaptive"}` | same | No `reasoning` field (provider default); `budget_tokens` dropped with a warning |
| `enable_thinking: true / false` | Image probe; reward models (Qwen); user settings | Provider default / thinking off |
| `chat_template_kwargs.enable_thinking` | RSI member optimizer | As `enable_thinking`; other keys in `chat_template_kwargs` are tried (below) |
| `thinking_budget`, `thinking_strategy` | User settings only | Removed with a warning (no portable equivalent) |
| `max_completion_tokens` | User settings | `max_output_tokens` |
| `seed` | Symphony tree build (`retrieval/build/tree/one_shot.py`) | Tried: sent, and dropped for that model after a refusal |
| `n`, `logit_bias`, `presence_penalty`, `frequency_penalty`, `prediction` | User settings | Tried |
| `logprobs`, `top_logprobs`, `return_token_ids` | ReActAgent when online-RL capture is on (`react_agent.py`) | Tried (Responses logprobs are a non-goal) |
| `parent_session_id`, `turn_num`, `agent_hint`, `cache_salt`, `cache_sharing` | KV-cache affinity hooks | Never sent (D-05) |
| `context_window` | Model catalog | Already never sent (#2922) |
| `stop` | User settings | Already tried (#2893) |

**How each rule works:**

- **Translation** happens before the body is built. The translated keys are removed from the extras and from `extra_body`. Precedence stays as in Chat mode: a raw `reasoning` dict passed by the caller is sent unchanged (bug fix decision from Part 1), and an old switch wins over a config-level `ReasoningConfig`, with today's warning. The ChatGPT-login client's default (`{effort: "medium", summary: "auto"}`, `openai_account_model_client.py`) applies only when neither is set; today it ignores an "off" switch.
- **"Tried" fields** reuse `RequestParameterFallback` (`llm/utils/request_parameter_fallback.py`). Since #2954 it has a general matcher, `_rejects_field`, used today for `stop` and `top_p`. A new `retry_without_fields=` list adds the fields above. Names shorter than three letters (`n`) match only a structured `param` or a quoted name: a plain search for "n" would match "(n/a)".
- **Thinking off (D-04).**
  - Today `ReasoningConfig(mode="disabled")` leaves `reasoning` out (`reasoning.py`), and `effort: "off"` is sent raw.
  - After PR 6, Responses mode sends `{effort: "none"}`, unless the model's entry in the capability table (`REASONING_PROFILES` and `MODEL_REASONING_FALLBACKS` in `llm/reasoning_profiles.py`, looked up by `find_reasoning_profile`) has no "off" option. Those entries are:
    - Kimi K3 (Moonshot, DashScope, and OpenRouter's `moonshotai/kimi-k3*`);
    - GLM-5.3-Flash (on Zhipu's own service only);
    - the always-thinking models `qwen3-vl-*-thinking*`, `kimi-k2-thinking*`, `kimi-k2.7-code*`, `minimax-m1*` and `minimax-m2*`;
    - OpenAI `gpt-5*` before 5.1.
  - A refusal of `"none"` is retried once without `reasoning` (new `retry_without_disabled_reasoning`, with a matcher that also learns "invalid value / must be one of" wordings, which today's `_is_disabled_thinking_rejection` misses). The refusal is remembered per model.
  - Several models rely on that retry until the table learns them:
    - GLM-5.3-Flash through OpenRouter: it matches the `glm-5*` fallback, which allows "off".
    - GLM-5.3 itself, which Z.ai documents as forced thinking.
    - MiniMax M3.1-Flash.
    - Some newer OpenAI models.

    Sources are in 5.9. Updating the capability table for them is part of PR 6.
- **KV-cache affinity (D-05).** `supports_kv_cache_affinity()` (`openai_model_client.py`) checks only the cache mode, so it returns True in Responses mode today. `ResponsesModelClient` returns False and warns once. The affinity hooks then inject nothing, and evict/offload/prefetch are skipped. Affinity fields passed directly are removed.
- **Built-in tools.** Non-function tools (`web_search`, `mcp`, namespace, `custom`) and extra tool keys pass through unchanged.

#### 5.3.5 One mode setting everywhere (PR 14)

- Add `api_mode=` to `init_model` and `configure_model_client`.
- A helper moves `api_mode` from `model_info` extras into the client config for the three older builders.
- CLI: `--api-mode`, `OPENJIUWEN_API_MODE`, `apiMode` in `settings.json`.
- Browser runtime: pass the mode (or the whole `ModelClientConfig`) through `BrowserAgentRuntime`, `BrowserService` and `build_browser_worker_agent`, and read an environment variable in `build_runtime_settings`, so the separate MCP-server process used by `test_browser_tools.py` picks it up too.
- Prompt attachments: DashScope attachments become system messages, and Responses merges system messages into `instructions`. Treat Responses mode like Anthropic there (`harness/prompts/prompt_attachment_manager.py`).
- Clear errors for a wrong address: a GLM Chat base used in Responses mode (GLM's Responses address is reported to differ, see 5.9), and a hint on a 404 or 405 from `/responses`.
- Model groups: warn that they stay on Chat (`llm/routing/compiler.py`).

### 5.4 F2: give the model its earlier reasoning back

**Today.** `convert_messages` (`responses_utils.py`) turns an assistant message into one text message plus its `function_call` items. It never reads `reasoning_content` or metadata. In Chat mode, `reasoning_content` goes back on assistant messages with tool calls (`base_model_client.py`), and for DeepSeek models on every assistant turn (`openai_model_client.py`). What each client asks for today:

- **API-key client:** asks for neither the sealed copy nor a summary. `include` defaults to off (`openai_model_client.py`), and its reasoning plan sends `effort` only.
- **ChatGPT-login client:** asks for both, but only when no reasoning setting is given (`openai_account_model_client.py`). It flattens the summary into `reasoning_content` and throws the reasoning item away.
- **Stream reader:** reads summary parts and a top-level `text`, but not `content[]` `reasoning_text` (`_reasoning_text` in `responses_utils.py`). That is how DeepSeek and GLM send reasoning.

**Plan (PR 8, building on PR 7).**

1. For each request, rebuild the item list: text and tool calls always come from the current message. Saved reasoning is placed just before the `function_call` it led to, matched by `call_id`. Reasoning whose tool calls were removed by compression is dropped with them. Every drop writes a debug log with a reason.
2. Per-provider shape, from the rules table:

   | Target | What goes back | After a model or provider switch |
   | --- | --- | --- |
   | OpenAI (API key), ChatGPT login | The sealed reasoning item, whole, to the same host and model | Readable summary as plain text (O-1) |
   | OpenRouter | The sealed item with its `format` and `signature` fields, same model only | Readable summary as plain text |
   | DeepSeek, GLM | `{type: "reasoning", content: [{type: "reasoning_text", text}]}`; never `encrypted_content` or `include` | Readable text from `reasoning_content` |
   | Kimi | Readable text (Kimi returns no sealed copy) | Same |
   | Qwen (DashScope) | The sealed item where the model returns one (qwen4-max), else readable text | Readable text |
   | vLLM | Readable text (it refuses sealed input) | Same |
   | SGLang | Its own sealed item, else readable text | Readable text |
   | Unknown server | Nothing new (today's request) | – |

3. The API-key client asks for `reasoning.summary: "auto"` and `include: ["reasoning.encrypted_content"]` on OpenAI-family reasoning requests. On `api.openai.com` it also sends `reasoning.context: "all_turns"` for models that document it, so earlier turns' reasoning is actually used (5.9). OpenAI already includes the sealed copy by default when `store` is false (5.9), so `include` mainly matters for other OpenAI-style servers. "Thinking off" (`effort: "none"`), `mode: "disabled"` and no reasoning setting don't count as reasoning requests, so they never ask. This is why PR 6 lands first. An explicit caller setting still wins.
4. Token budget: all four token counters count only content and tool calls today (`core/context_engine/token/tiktoken_counter.py`, `tiktoken_model_counter.py`, `native_tokenizer_counter.py`, `string_length_counter.py`). One helper next to `token/base.py` adds the readable reasoning text, plus the saved `reasoning_tokens` for items that hold only a sealed copy, so compression still starts on time.
5. Off switch: `extensions.responses.reasoning_replay: "off"` gives exactly today's request. It is removed from the extras so it never reaches the body.
6. Chat mode is not touched.

### 5.5 F3: add tools while a task runs

**Today.**

- **Where tools go.** Tools go only in the top-level `tools` list (`build_request_body` in `responses_utils.py`). The ReAct loop re-reads its tool list before each model call when the registry changes (`react_agent.py`).
- **Tool search** is `ProgressiveToolRail` (`harness/rails/progressive_tool_rail.py`). It hides deferred tools and offers `tool_search` and `tool_call`. A found tool is approved for that session, together with a fingerprint of its definition, and can then be run only through `tool_call(name, args)` ("relay" mode). `before_tool_call` refuses direct calls to hidden tools.
- **`add_ability`** (`core/single_agent/ability_manager.py`) writes to the one ability manager per agent instance. Its revision counter is shared, so a tool added for one session reaches every running session of that agent.

**Plan.**

- **PR 9: announce tools added mid-task.**
  - A pure planner module (`llm/utils/responses_tool_layout.py`) remembers the order in which tools were first sent, from short notes on earlier replies.
  - New tools are announced with an `additional_tools` entry at the point where they appeared; the top-level list and the start of the request stay the same.
  - If a tool is removed or changed, or the notes are lost, the planner resets to a full list and logs why.
  - The note goes only on the final chunk. Each function-call chunk already carries `finish_reason="tool_calls"` (`_done_output_item_chunk`), so "the first chunk with a finish reason" is not a safe marker.
  - Turned on by the rules table for OpenAI and ChatGPT login, and for Kimi, which documents the same item and says appending keeps its cache (5.9). DeepSeek, GLM, Qwen, vLLM, SGLang, OpenRouter and unknown servers keep today's full list. DeepSeek in particular would silently drop an announcement and lose the tool. `announce_tools: "off"` in the options block turns it off per model.
- **PR 16: tool search offers found tools directly; code can add tools to one task.**
  - `progressive_tool_discovered_exposure: "relay" | "direct" | "auto"` (default `"relay"`, today's behaviour). In direct mode, this session's found tools are added to the tool list in the order found, and only while they are still registered, hidden and unchanged (same fingerprint). The model calls them by their own name, after the same checks as `tool_call`. Prompts in English and Chinese.
  - `ProgressiveToolRail.activate_tools(session, names)` lets a rail or outside app add tools to one running task. It refuses unknown, visible or helper tools. A tool brand new to the task is registered hidden, then activated. Other sessions on the same agent don't see it.
  - On deepseek-flash, found tools could instead load through DeepSeek's client-run `tool_search`, which keeps the cached start (5.9).
- **Live test.** How often the model calls a newly added tool correctly (the issue's test), at the pass bars in section 8.3.

### 5.6 F4: let tools hand images, PDFs, audio and video to the model

**Today.**

- **Tool results** become `function_call_output` with a plain-text `output` (`convert_messages` in `responses_utils.py`). List content is flattened to text by `_content_as_text`, so image parts are lost.
- **Pictures from tool results** are collected by ReActAgent after the whole batch, and added as one user message after all the results (`react_agent.py`). The loop discards each result's `tool_call_id`, so the model has to guess which call made which picture.
- **User-message parts in Responses mode:** only text and Chat-style `image_url` parts survive (`_user_content_parts` in `responses_utils.py`). `input_image`, agent-core's own `{type: "image"}`, files, audio and video are dropped silently; a test pins the video drop. In Chat mode, user-message parts pass through unchanged.
- **Browser screenshots** (confirmed by a live run on 26 Nov, Chat mode, through OpenRouter): the screenshot tool message is text only, and the model replies that it can't see the image. There are four separate causes:
  1. The patched browser MCP clients (`browser_move/clients/stdio_client.py`, `streamable_http_client.py`) write `[binary content: image/png]` and ignore `include_image_content`. They replace the MCP clients for the whole process (`playwright_runtime/browser_tools.py`), so other MCP servers lose images too once a browser agent exists.
  2. `build_playwright_mcp_config` (`playwright_runtime/config.py`) never sets `include_image_content=True`.
  3. The browser rail returns a plain dict, and the core image collector reads only `ToolOutput.data` (`react_agent.py`).
  4. The rail checks image support on the inner ReAct agent (False) for the system prompt and batch screenshots, but on the DeepAgent (True) for the tool list (`playwright_runtime/runtime.py`). So vision models are told not to take screenshots, while being offered the tool.
- **Tool authors** have no helper for returning images (no `make_tool_image` or similar exists).

**Plan.**

- **PR 10, bug fix (screenshots).**
  - Fix all four causes: the browser MCP clients use the shared MCP result converter; set `include_image_content=True`; let the core collector accept a plain dict that carries `multimodal`; check image support on the DeepAgent.
  - Take `multimodal` out before the rail's `json.dumps` and journal writes, so base64 isn't copied into the text.
  - Add the existing `MultimodalContextSummarizerRail` to the browser sub-agent, so old screenshots don't pile up.
- **PR 11, images inside tool results.**
  - `make_tool_image` and `tool_output_with_attachments` in `core/foundation/tool/` (the second builds a tool result that carries pictures, and from PR 12 other attachments too); MCP and client tools switched over with identical output.
  - The extra picture message records which call made each image (a metadata key).
  - Where the rules table allows it, images are folded into that call's `function_call_output` as an `[input_text, input_image]` list: OpenAI, OpenRouter, Kimi, Qwen, and DeepSeek's flash model. GLM, vLLM, SGLang and unknown servers keep today's layout. `tool_image_placement` in the options block overrides the choice per model.
  - If a provider refuses the list layout, retry once with today's layout and remember it per model.
  - Images are checked against the provider's limits with Pillow, which becomes a direct core dependency (it is already installed on every setup through `pdfplumber` and `python-pptx`, but only the `mobile-gui` extra names it): shrink if too large, convert formats it doesn't take, and replace broken data with a short note. Kimi gets base64 data URLs only.
  - The image-support cache key (`harness/image_modality_probe.py`) has no protocol and probes user-message images only. PR 11 adds the protocol to the key.
- **PR 12, PDFs, audio and video.**
  - A general helper, `make_tool_attachment`, and new `file` / `audio` / `video` item types next to images. `tool_output_with_attachments` accepts them too.
  - **Responses mode, tool results:** PDFs go natively where the rules table allows it (OpenAI, OpenRouter; see 5.9). Elsewhere the extracted text goes instead, from a helper pulled out of `ReadFileTool._read_pdf` (`harness/tools/filesystem.py`, pdfplumber). No provider in scope accepts audio or video inside a tool result, so they always get a clear note saying the model can't take them.
  - **Responses mode, user messages:** `input_file` parts are kept (today dropped) where accepted (OpenAI, OpenRouter, GLM), and become extracted text elsewhere. Audio and video go natively where accepted (OpenRouter, depending on the model; Qwen's omni model), and become a note elsewhere. Nothing is dropped silently.
  - **Chat mode:** user messages stay as they are (passed through). Tool-produced files today leak base64 into the tool text (MCP audio and embedded resources, `core/foundation/tool/mcp/base.py`; client tools, `client.py`). They get the same fallback text or note: a listed Chat change (section 7).
  - The context summarizer rail learns to trim old files and audio, not only images.
- **Live "look and act" test.** A code shown only in a picture must be typed into another tool.

### 5.7 F5: live step-by-step updates, stop and retry

**Today.**

- **The stream reader** (`ResponsesStreamParser`, `responses_utils.py`, driven by `responses_transport.py`) has three gaps:
  - Every tool-call fragment is built with `index=0`, and chunk merging (`AssistantMessageChunk.__add__` in `message_chunk.py`) compares a fragment only with the last call. So two tool calls written at once get mixed up.
  - `output_item.done` is read only for `function_call` (`_done_output_item_chunk`), so text or reasoning sent only at the end of an item is lost.
  - Summary parts are joined without a separator while streaming (`_reasoning_delta_chunk`), but with a newline in the non-streaming path (`parse_response`).
- **A stream without `response.completed`** is reported as a finished answer (`message_from_stream_chunk`). A test from #2892 locks this in on purpose: `test_invoke_without_terminal_event_is_unchanged` (`tests/unit_tests/core/foundation/llm/test_responses_finish_reason.py`).
- **A broken stream line** raises "Invalid OpenAI account SSE JSON: {raw}" with the whole raw text (`parse_sse_block`); one Symphony test matches that text (`tests/unit_tests/symphony/test_model_temperature_fallback.py`).
- **Retries today.** `ModelAnomalyDetectionRail` (`harness/rails/model_anomaly_detection_rail.py`, on by default in DeepAgent):
  - retries repeated output and stream timeouts up to 2 times, even after output was shown;
  - retries other transient failures up to 3 times, but only before visible output.
  - "Visible output" is set only for text and reasoning, never for tool-call arguments (`react_agent.py`).
  - Nothing tells callers that a retry restarted the answer.
- **What callers receive.** ReActAgent streams `llm_reasoning`, `llm_output` and `llm_usage` frames (`react_agent.py`). New user instructions ("steer") are read only at the start of the next loop round (`_drain_steering_batch`). Nothing can stop a running stream.
- **Outside apps.** `HostCapability` (`openjiuwen/harness_protocol/models.py`) has 11 values, including `MODEL_REQUEST_OBSERVATION`. The native harness maps text to output deltas and tools to item events (`harness_providers/native/harness.py`).

**Plan.**

- **PR 5, bug fix (stream reading).**
  - Merge tool-call fragments by their item id.
  - Recover text and reasoning sent only at `output_item.done`, without doubling.
  - Put a newline between summary parts.
  - A short, neutral error for a garbled line (at most 500 characters, naming the event type), with the Symphony test updated after reading `openjiuwen/symphony/AGENTS.md`.
  - A stream that is cut off, drops, or carries a garbled event raises `ResponsesStreamInterruptedError` with a reason (connection lost, missing closing event, garbled event). `response.cancelled` ends the stream as an error that is never retried. The #2892 test is inverted, and the Symphony stream helper sends `response.completed`.
  - Until PR 15 adds the new retry rule, the existing anomaly-detection rail handles this error. A break before any output, or while a tool call's arguments are being written, is retried as today (up to 3 times). A break after answer text was shown ends with an error instead of a cut-off answer. An agent without the rail gets the error with no retry.
- **PR 13, typed updates in the model layer.**
  - `ModelStreamEvent` with kinds: response started, item started, reasoning delta, text delta, arguments delta, item done, response done, response failed, stream interrupted, provider event.
  - `Model.stream(stream_events=True)` asks for them. They come from PR 7's per-item collector, and the argument is never sent to the provider.
  - Event-only chunks are skipped for timing, chunk counts and the session tracer.
  - With the option off, output is unchanged.
- **PR 15, the agent.**
  - `stream_model_events` and `interrupt_stream_on_steer` on `ReActAgentConfig` and `DeepAgentConfig`, both off, copied to the inner ReAct agent; `llm_stream_event` frames carry the updates.
  - `ctx.request_model_stream_stop(reason)` lets a rail stop an answer partway. A waiting user instruction, with `interrupt_stream_on_steer` on, does the same. The turn then takes the instruction, honours a force-finish, or ends as `stream_stopped`.
  - **Retry rule (D-11).** A `ResponsesStreamInterruptedError` is retried up to N times (`stream_interrupt_max_retries`, O-2), with its own counter and backoff, whether or not output was shown. Cancelled streams, context-length errors and existing "don't retry" markers are not retried.
  - Before each retry, a restart notice is sent to every caller, not only those that asked for typed updates, so they drop the partial answer. The CLI shows it as one line ("connection lost, retrying"). The partial answer never reaches the stored conversation (the exception skips `add_messages`).
- **PR 17, outside apps.**
  - `HostCapability.MODEL_STREAM_OBSERVATION`, additive and optional.
  - When a host declares it, the native harness turns on `stream_model_events` and maps updates onto existing item events (item types reasoning, message, function_call), with argument updates batched at 1 KB or 200 ms. Every opened item is closed on failure or interruption.
  - The native_v2 adapter (`agent_teams/harness/protocol_adapter.py`) sets up its inner agent differently, so it needs its own wiring after `agent.start`.
- **Resume.** Only OpenAI's background mode and self-hosted vLLM can continue a cut stream (see 5.9). Elsewhere, "recovery" in the issue means this retry.

### 5.8 Failure handling summary

| Failure | Where it is caught | Result |
| --- | --- | --- |
| Provider refuses a "tried" setting (`seed`, `stop`, temperature, …) | `RequestParameterFallback`, before any output | One retry without it; remembered per model by that client |
| Provider refuses `effort: "none"` | Same | One retry without `reasoning`; thinking stays at the provider default, with a warning |
| Provider refuses images inside a tool result | Same | One retry with today's separate-message layout; remembered per model |
| Stream cut off, dropped or garbled | Stream reader → `ResponsesStreamInterruptedError` → anomaly-detection rail | Up to N retries; restart notice; partial answer discarded |
| Stream cancelled | Stream reader | Error, not retried |
| A sealed reasoning item can't go to the target | Request builder | Readable summary as plain text instead (O-1), with a debug log |
| Saved items missing or of an unknown version | Request builder | That turn is rebuilt as today, with no reasoning items |
| Image too large or broken | Image check (PR 11) | Shrunk, converted, or replaced by a short note |

### 5.9 Per-provider facts

All facts below come from provider documentation, or from source code for the self-hosted servers, read on **2026-11-26**. DeepSeek's tool loading was re-read on **2026-12-04** (DeepSeek documented it after the first reading). Source keys are listed after the tables. **Not documented** means the provider's documentation doesn't describe that behaviour.

agent-core doesn't rely on undocumented behaviour, because it can change at any time: the rules table treats it as unsupported and keeps today's behaviour there. Documented facts become rows in the rules table, and each rule that a provider might still refuse has a fallback (5.8).

**Table A: address, state and reasoning**

| Provider | Responses address | Keeps the conversation on the server? | Reasoning goes back as | Can thinking be turned off? |
| --- | --- | --- | --- | --- |
| OpenAI | `https://api.openai.com/v1/responses` [O-ref] | Yes: `store` defaults to true; `previous_response_id` supported [O-ref, O-conv]. agent-core sends `store: false` | Sealed item (`encrypted_content`) plus `summary`, sent back with the tool outputs [O-reason, O-fc]. With `store: false`, the sealed copy is included by default [O-reason]. Summaries "may" need organisation verification on the latest models [O-reason] | `effort: "none"` exists, but some models refuse it (GPT-6 Astra, GPT-6.2 Astra, GPT-6.2 Sol, GPT-6.1 Sol) [O-reason] |
| OpenRouter | `https://openrouter.ai/api/v1/responses` (beta) [OR-ov] | No: `store: true` or `previous_response_id` gives 400 [OR-ov] | Earlier output items sent back in order, with `content`, `summary`, `signature` and `encrypted_content` unchanged [OR-rt] | `none` disables reasoning; models flagged "mandatory" refuse it [OR-rt] |
| DeepSeek | `https://api.deepseek.com/responses` (same base as Chat) [DS-guide] | No: `store` always false; no `previous_response_id`, `background` or `include` [DS-guide] | Readable `reasoning_text` only; no summary or sealed copy [DS-guide]. In Chat, reasoning must be passed back in tool loops or the request fails with 400 [DS-think]; the Responses guide doesn't say (**not documented** for Responses) | `none` turns it off; on by default [DS-ref, DS-think] |
| Kimi (Moonshot) | `https://api.moonshot.ai/v1/responses`, for kimi-k3, kimi-k3.1-pro and kimi-k3.1-pro-highspeed [K-ref] | No: `store` always false [K-ref] | Readable text (`content` or `summary`; content wins). No sealed copy: `encrypted_content` is always null [K-ref] | No: effort is low, high or max; K3 always thinks [K-ref, K-ts] |
| GLM (Zhipu) | `https://open.bigmodel.cn/api/v1/responses`, **not** the Chat base `/api/paas/v4` [G-intro]. Z.ai: `https://api.z.ai/api/v1` [Z-key]. Accounts that ever had a Coding Plan can use GLM-5.3 only through Chat [Z-53] | Can, off by default (`store: false`; ids kept 7 days) [G-intro, G-ref] | Readable `reasoning_text` only [G-ref]. Chat docs ask for thinking to be returned with tool results [Z-mode] | Responses reference: `none` and `minimal` skip thinking [G-ref]. But GLM-5.3 and GLM-5.3-Flash "use forced thinking" and accept only max, high or low [Z-think]. The two pages conflict (see below) |
| Qwen (DashScope) | `https://{WorkspaceId}.{region}.maas.aliyuncs.com/compatible-mode/v1/responses` [Q-resp] | Yes by default (`store: true`, 7 days) [Q-resp]. agent-core sends `store: false` | qwen4-max with `summary: "auto"` returns a summary plus a sealed copy ("return the ciphertext unchanged"); other models stream `reasoning_text` [Q-resp] | qwen4-max accepts `none` [Q-resp]; other models **not documented** |
| vLLM (self-hosted) | `/v1/responses` [V-src] | Only with `VLLM_ENABLE_RESPONSES_API_STORE=1`; in memory [V-src] | Refuses sealed input ("Encrypted content is not supported"); uses readable content [V-src] | `none` sets `enable_thinking` false [V-src] |
| SGLang (self-hosted) | `/v1/responses` [S-src] | Only with `--enable-response-store` [S-src] | Reads back its own sealed copy [S-src] | **not documented** |

**Table B: tool output, tools mid-task and streams**

| Provider | Images in tool results | PDFs in tool results | Audio and video | Announce a tool mid-task | Stream events and resume |
| --- | --- | --- | --- | --- | --- |
| OpenAI | Yes: `output` may be a list of `input_text`, `input_image`, `input_file` [O-ref]. PNG, JPEG, WEBP, still GIF; oversized images are refused, not resized [O-img] | Yes (`input_file`, under 50 MB) [O-ref, O-file] | Not in Responses (text and image input only) [O-aud] | Yes: `additional_tools` item, effective from its position [O-ts]. Changing loaded tools breaks the cache after that point [O-ts] | Standard events with `sequence_number` [O-se]. Resume only in background mode (`starting_after`) [O-bg] |
| OpenRouter | Yes; non-text parts reach multimodal models only [OR-tc] | Yes [OR-tc] | User input: `input_audio` (base64 wav or mp3) and `input_video`, depending on the model [OR-aud, OR-vid]. In tool results: **not documented** | Its own `openrouter:tool_search` with `defer_loading`, cache preserved [OR-ts]. `additional_tools`: **not documented** | Same names as OpenAI, plus keep-alive comments; a mid-stream error arrives as `response.failed` on HTTP 200. No resume [OR-str] |
| DeepSeek | Yes, on deepseek-flash only [DS-ref]. 32 MiB per inline image [DS-guide] | No (files only in user messages, by file id) [DS-guide] | No [DS-ref] | `additional_tools`: no. Unknown item types are ignored silently [DS-ref], so an announcement would lose the tool. On deepseek-flash only, a client-run `tool_search` loads tools in place: the model sends a `tool_search_call`, the client answers with a `tool_search_output` holding the definitions, and the cached start is kept [DS-tools]. Chat Completions has no such loading [DS-tools] | Standard plus `reasoning_text` events; no `[DONE]`; no resume or cancel [DS-guide] |
| Kimi | Yes; base64 data URLs only ("public http(s) URLs are not supported") [K-ref] | No `input_file` [K-ref] | Not in Responses [K-ref] | Yes: `additional_tools`, effective from its position. Top-level tools don't affect cache hits; appending keeps the cached start [K-ref, K-dyn] | Reasoning streams as summary events only [K-ref] |
| GLM | No: tool `output` is a string only [G-ref] | No [G-ref] | Not in Responses; Chat takes video [G-ref, Z-chat] | No [G-ref] | Standard plus `reasoning_text`; no `[DONE]`; no cancel [G-ref, G-intro] |
| Qwen (DashScope) | Yes (`input_text`, `input_image`) [Q-resp]. Up to 8K; JPEG/PNG only between 4K and 8K; base64 up to 50 MiB [Q-vis] | No: "input_file, output_text, audio, and video types are not supported" in tool output [Q-resp] | User messages only, on qwen3.8-omni-flash (`input_audio`, `input_video`) [Q-resp, Q-omni] | `additional_tools` **not documented**; `allowed_tools` supported [Q-resp] | No `function_call_arguments` events listed: arguments arrive whole [Q-resp] |
| vLLM | Copied into a Chat tool message; effect **not documented** [V-src] | **not documented** | **not documented** | Accepted, but moved into the top-level tool list (no cache saving) [V-src] | Resume with `starting_after` when its store is on [V-src] |
| SGLang | No: list output is flattened to text, images dropped [S-src] | No [S-src] | **not documented** | **not documented** | No resume [S-src] |

**Design rules that follow from these facts.**

- **PDFs** go inside tool results only on OpenAI and OpenRouter; Qwen doesn't take them there. In user messages, `input_file` also works on GLM. Everywhere else, the extracted text goes instead (5.6).
- **Audio and video** always get a note inside tool results, because no provider in scope accepts them there. In user messages, they go natively to OpenRouter (depending on the model) and to Qwen's omni model, which takes video by URL or as base64 under 10 MB [Q-omni] (5.6).
- **DeepSeek never gets an `additional_tools` item.** It would be dropped silently and the tool lost. Its own `tool_search` loads tools only in answer to the model's search call, so it can serve tool search (PR 16) but not tools added by code (PR 9). vLLM accepts the item but saves nothing, so announcements stay off there too (5.5).
- **GLM-5.3 and GLM-5.3-Flash are treated as never-off.** Their model page says they always think [Z-think], while the general Responses reference says `none` skips thinking [G-ref]; the design follows the more specific model page. Today's capability table lists only GLM-5.3-Flash, and only for Zhipu, so PR 6 adds the rest. The one-retry fallback covers any route where the rule is wrong (5.3.4).
- **On OpenAI, earlier turns' reasoning counts only with `reasoning.context: "all_turns"`.** With `current_turn`, reasoning from earlier turns "can remain in the API payload", but isn't used; only the active turn's is [O-reason]. The GPT-5.6 family defaults to `all_turns`, earlier models default to `current_turn`, and GPT-6.1 Sol also supports `all_turns` [O-ref, O-reason]. So on `api.openai.com` the request builder sends `reasoning.context: "all_turns"` for the models that document it, and leaves it unset for the rest, where only the current turn's reasoning is used. Earlier items are still sent there, which the docs allow. The ChatGPT-login backend and OpenRouter don't document the setting, so it isn't sent to them. OpenAI also drops reasoning from another model family by itself, which matches the same-model rule in D-08 [O-reason] (5.4).
- **MiniMax M3.1-Flash and some newer OpenAI models refuse `"none"`** [MM, O-reason]. PR 6 adds them to the capability table; until then the one-retry fallback covers them (5.3.4).

**Notes for implementation.** Qwen sends tool-call arguments whole at the end of an item; PR 5's recovery of text sent only at `output_item.done` already handles this (5.7).

**Sources** (all read 2026-11-26):

- **OpenAI**
  - O-ref: <https://developers.openai.com/api/reference/resources/responses/methods/create>
  - O-reason: <https://developers.openai.com/api/docs/guides/reasoning>
  - O-conv: <https://developers.openai.com/api/docs/guides/conversation-state>
  - O-fc: <https://developers.openai.com/api/docs/guides/function-calling>
  - O-ts: <https://developers.openai.com/api/docs/guides/tools-tool-search>
  - O-img: <https://developers.openai.com/api/docs/guides/images-vision>
  - O-file: <https://developers.openai.com/api/docs/guides/file-inputs>
  - O-aud: <https://developers.openai.com/api/docs/guides/audio-chat-completions>
  - O-bg: <https://developers.openai.com/api/docs/guides/background>
  - O-se: <https://developers.openai.com/api/reference/resources/responses/streaming-events>
- **OpenRouter**
  - OR-ov: <https://openrouter.ai/docs/api/reference/responses/overview>
  - OR-tc: <https://openrouter.ai/docs/api/reference/responses/tool-calling>
  - OR-rt: <https://openrouter.ai/docs/guides/best-practices/reasoning-tokens>
  - OR-ts: <https://openrouter.ai/docs/guides/features/server-tools/tool-search>
  - OR-aud: <https://openrouter.ai/docs/guides/overview/multimodal/audio>
  - OR-vid: <https://openrouter.ai/docs/guides/overview/multimodal/videos>
  - OR-str: <https://openrouter.ai/docs/api/reference/streaming>
- **DeepSeek**
  - DS-ref: <https://api-docs.deepseek.com/api/create-response>
  - DS-guide: <https://api-docs.deepseek.com/guides/responses_api>
  - DS-think: <https://api-docs.deepseek.com/guides/thinking_mode>
  - DS-tools: <https://api-docs.deepseek.com/guides/tool_calls> ("Deferred Tool Loading")
- **Kimi**
  - K-ref: <https://platform.kimi.ai/docs/api/responses>
  - K-dyn: <https://platform.kimi.ai/docs/guide/use-dynamic-tool-loading>
  - K-ts: <https://platform.kimi.ai/docs/guide/troubleshooting>
- **GLM (Zhipu)**
  - G-intro: <https://docs.bigmodel.cn/cn/guide/develop/responses/introduction>
  - G-ref: <https://docs.bigmodel.cn/api-reference/response/创建-response>
- **Z.ai**
  - Z-key: <https://docs.z.ai/devpack/notice/api-key-management>
  - Z-think: <https://docs.z.ai/guides/capabilities/thinking>
  - Z-mode: <https://docs.z.ai/guides/capabilities/thinking-mode>
  - Z-chat: <https://docs.z.ai/api-reference/llm/chat-completion>
  - Z-53: <https://docs.z.ai/guides/llm/glm-5.3>
- **Qwen (DashScope)**
  - Q-resp: <https://www.alibabacloud.com/help/en/model-studio/qwen-api-via-openai-responses>
  - Q-omni: <https://www.alibabacloud.com/help/en/model-studio/qwen-omni>
  - Q-vis: <https://www.alibabacloud.com/help/en/model-studio/vision>
- **Self-hosted servers**
  - V-src: vLLM source at commit `b7186d1`, <https://github.com/vllm-project/vllm/tree/b7186d137addf271d4dd24c8d73c9985437baddc/vllm/entrypoints/openai/responses>
  - S-src: SGLang source at commit `32129ac`, <https://github.com/sgl-project/sglang/blob/32129ac985f9c6f48f06060928eada7bc97a246e/python/sglang/srt/entrypoints/openai/serving_responses.py>
- **MiniMax**
  - MM: <https://platform.minimax.io/docs/api-reference/responses-create.md>

## 6. Impact and implementation

### 6.1 Roadmap: 18 PRs in 5 phases

Each PR will have its own sub-issue under #2898.

| Phase | # | PR (what it does) | Feature | Needs |
| --- | --- | --- | --- | --- |
| 1. Separate connector | 1 | `test(llm)`: save exact copies of today's Chat and ChatGPT-login requests (Chat safety net) | F1, F6 | – |
| | 2 | `fix(llm)`: set Responses requests up the way Chat does (address, login header, session headers, ready-made items, image and file parts) | F1 | – |
| | 3 | `fix(llm)`: reuse and close Responses network connections (connection leak) | F1 | – |
| | 4 | `refactor(llm)`: move the Responses code into `ResponsesModelClient`, with no change to what it sends | F1 | 1, 2, 3 |
| 2. Shared building blocks | 5 | `fix(llm)`: read streamed replies completely; recognise a cut-off, dropped or garbled stream | F5 | – |
| | 6 | `feat(llm)`: send provider settings correctly (built-in tools passed through; Chat-only settings translated or dropped) | F1 | 4 |
| | 7 | `feat(llm)`: save everything the model returns with each reply; the rules table, options block and request plan | F1, F2 | 4, 5 |
| 3. The four abilities | 8 | `feat(llm)`: send reasoning back at every tool step | F2 | 6, 7 |
| | 9 | `feat(llm)`: announce tools added mid-task | F3 | 7 |
| | 10 | `fix(harness)`: make browser screenshots reach vision models | F4 | – |
| | 11 | `feat(llm)`: put tool images inside tool results, fit them to provider limits, and a helper for tool authors | F4 | 7 |
| | 12 | `feat(llm)`: PDFs, audio and video in tool results and user messages, with fallbacks | F4 | 11 |
| | 13 | `feat(llm)`: typed stream updates for callers that ask | F5 | 5, 7 |
| 4. Agent and settings | 14 | `feat(llm,harness)`: one mode setting wherever a model is built; Chat stays the default | F1 | 8 |
| | 15 | `feat(agent)`: the agent passes updates on, can stop an answer partway, and retries a broken stream up to N times | F5 | 13 |
| | 16 | `feat(harness)`: tool search can offer found tools directly; code can add tools to one running task | F3 | 9 |
| | 17 | `feat(harness-protocol)`: outside apps can ask for live updates | F5 | 15 |
| 5. Prove it | 18 | `test(system)`: provider matrix, tool-success benchmark, and the existing browser tests in Responses mode | F6 | 10, 12, 14, 16, 17 |

**Dependencies.** An arrow means "must merge first".

```mermaid
flowchart TD
    P1["1 Chat safety net"]
    P2["2 Requests like Chat"]
    P3["3 Connection leak"]
    P5["5 Stream reading"]
    P10["10 Browser screenshots"]
    P1 --> P4["4 Own connector"]
    P2 --> P4
    P3 --> P4
    P4 --> P6["6 Provider settings"]
    P4 --> P7["7 Save replies + shared pieces"]
    P5 --> P7
    P5 --> P13["13 Typed stream updates"]
    P6 --> P8["8 Reasoning back"]
    P7 --> P8
    P7 --> P9["9 Tools mid-task"]
    P7 --> P11["11 Tool images"]
    P7 --> P13
    P8 --> P14["14 Mode setting everywhere"]
    P9 --> P16["16 Tool search + code-added tools"]
    P11 --> P12["12 PDF, audio, video"]
    P13 --> P15["15 Agent updates, stop, retry"]
    P15 --> P17["17 Outside apps"]
    P10 --> P18["18 Prove it"]
    P12 --> P18
    P14 --> P18
    P16 --> P18
    P17 --> P18
```

### 6.2 External API changes (for the issue's empty section)

One row per new or changed public name. "Public" means exported, documented, or part of a config, protocol or stored format.

| Name | Module | PR | Kind | What it is |
| --- | --- | --- | --- | --- |
| `ResponsesModelClient` | `core.foundation.llm.model_clients` | 4 | New | The Responses connector (the issue's "ResponsesAdapter"). The factory returns it for API-key configs with `api_mode="responses"` |
| `OpenAIModelClient` in Responses mode | `core.foundation.llm.model_clients` | 4 | Deprecated | Still works through a one-way hand-off to `ResponsesModelClient`, and warns once |
| `OpenAIAccountModelClient` | `core.foundation.llm.model_clients` | 4 | Changed (internal shape) | Becomes a thin subclass of `ResponsesModelClient`; same behaviour and same public API |
| `ResponsesStreamInterruptedError` and its `reason` (connection lost, missing closing event, garbled event) | `core.foundation.llm` | 5 | New | Raised when a Responses stream breaks. Subclass of the existing `OpenAIAccountResponsesError` |
| End of a stream without `response.completed` | `core.foundation.llm` | 5 | Changed | Was a finished answer; becomes `ResponsesStreamInterruptedError` |
| Reasoning "off" in Responses mode | `core.foundation.llm.reasoning` | 6 | Changed | Sends `reasoning.effort: "none"` instead of leaving `reasoning` out (D-04) |
| Old thinking switches, `max_completion_tokens`, Chat-only extras in Responses mode | `core.foundation.llm` | 6 | Changed | Translated, or dropped after a refusal, instead of sent raw (D-03) |
| KV-cache affinity in Responses mode | `core.foundation.llm` | 6 | Changed | Warns and switches off (D-05) |
| Built-in and namespace tools (`web_search`, `mcp`, `custom`, …) and extra tool keys (`defer_loading`) | `core.foundation.llm` | 6 | Changed | Passed through instead of refused |
| `ModelClientConfig.extensions.responses` | `core.foundation.llm.schema` | 7 | New | One options block for per-model Responses switches |
| `responses_items` (metadata key on `AssistantMessage`, versioned) | `core.foundation.llm.schema` | 7 | New stored field | `{version, origin {provider, host, model}, reasoning_tokens, items}`; kept in sessions and checkpoints |
| `extensions.responses.reasoning_replay` | `core.foundation.llm.schema` | 8 | New | `"auto"` (default) or `"off"` |
| Reasoning request in the API-key client | `core.foundation.llm` | 8 | Changed | Adds `reasoning.summary` and `include: ["reasoning.encrypted_content"]` for OpenAI-family reasoning requests, and `reasoning.context: "all_turns"` for OpenAI models that document it |
| `extensions.responses.announce_tools` | `core.foundation.llm.schema` | 9 | New | `"auto"` (default) or `"off"`: whether tools added mid-task are announced in place, where the provider documents it |
| `make_tool_image`, `tool_output_with_attachments` | `core.foundation.tool` | 11 | New | Helpers for tool authors to return images (the second also takes other attachments from PR 12) |
| `extensions.responses.tool_image_placement` | `core.foundation.llm.schema` | 11 | New | Override: images inside the tool result, or today's separate message |
| `make_tool_attachment` | `core.foundation.tool` | 12 | New | Helper for tool authors to return PDFs, audio and video, used with `tool_output_with_attachments` |
| `ModelStreamEvent`, `ModelStreamEventKind` | `core.foundation.llm.schema` | 13 | New | Typed stream updates |
| `Model.stream(..., stream_events=False)` | `core.foundation.llm` | 13 | Changed (new optional argument) | Asks for typed updates; never sent to the provider |
| `api_mode` on `init_model`, the ReAct agent's model setup, the CLI (`--api-mode`, `OPENJIUWEN_API_MODE`, `apiMode` in settings) and the browser runtime | `core`, `harness` | 14 | Changed (new optional setting) | One mode setting wherever a model is built; unset means Chat |
| `stream_model_events`, `interrupt_stream_on_steer` | `ReActAgentConfig`, `DeepAgentConfig` | 15 | New | Pass updates on; let a new user instruction stop an answer (both off) |
| `stream_interrupt_max_retries` | `harness` (anomaly-detection rail) | 15 | New | N for broken-stream retries |
| `ctx.request_model_stream_stop(reason)` | `core.single_agent.rail` | 15 | New | Lets a rail stop an answer partway |
| `llm_stream_event` output frame | `core.single_agent` | 15 | New | Carries typed updates to callers that asked |
| `progressive_tool_discovered_exposure` (`"relay"`, `"direct"`, `"auto"`) | `DeepAgentConfig`; manifest `ProgressiveToolInput` | 16 | New | Default `"relay"` keeps today's behaviour |
| `ProgressiveToolRail.activate_tools(session, names)` | `harness.rails` | 16 | New | Adds tools to one running task, for that session only |
| `HostCapability.MODEL_STREAM_OBSERVATION` | `harness_protocol` | 17 | New (additive) | Outside apps opt in to live model updates |

### 6.3 Affected modules

| Module (under `openjiuwen/`) | What changes | PRs |
| --- | --- | --- |
| `core/foundation/llm/` (connectors, `utils/`, `schema/`, `reasoning.py`, `model.py`) | New connector, request builder, stream reader, rules table, options block, typed updates | 1–9, 11–14 |
| `core/foundation/tool/` (`base.py`, new helpers) and `core/foundation/tool/mcp/` | Helpers for tool images and files; MCP audio and files no longer leak base64 into text | 11, 12 |
| `core/single_agent/agents/react_agent.py` | Images linked to their tool call; saved items kept through the reply rebuild; stream closing; update frames; stop partway | 3, 5, 7, 11, 12, 15 |
| `core/single_agent/rail/base.py` | `ctx.request_model_stream_stop` | 15 |
| `core/context_engine/` (token counters, compressors, offloaders) | Count replayed reasoning; keep saved items through compression (tests) | 7, 8 |
| `core/session/` (checkpointer, history store, tracer) and `extensions/checkpointer/` | Saved items survive checkpoints (tests); tracer ignores update-only chunks | 7, 13 |
| `extensions/observability/` | Exported traces show a summary of saved items | 7 |
| `harness/rails/progressive_tool_rail.py`, `harness/tools/tool_discovery/`, `harness/prompts/sections/progressive_tool_rail.py` | Direct mode; `activate_tools` | 16 |
| `harness/rails/model_anomaly_detection_rail.py` | Broken-stream retry up to N | 15 |
| `harness/rails/agent_mode_rail.py` | Tests for tools changing in plan mode | 16 |
| `harness/deep_agent.py`, `harness/schema/`, `harness/factory.py`, `harness/image_modality_probe.py` | New agent settings passed to the inner ReAct agent; image-support cache key | 11, 15, 16 |
| `harness/tools/browser_move/`, `harness/subagents/browser_agent.py`, `harness/rails/_multimodal.py` | Screenshot fix; mode setting for the browser worker | 10, 14 |
| `harness/cli/` | `--api-mode` and matching settings | 14 |
| `harness/persistent_agent/` | Saved items survive persistent-agent records (tests) | 7 |
| `harness_protocol/` | New optional host capability | 17 |
| `harness_providers/native/`, `agent_teams/harness/protocol_adapter.py` | Map live updates to existing item events (native and native_v2) | 17 |
| `symphony/` (tests only: `tests/unit_tests/symphony/test_model_temperature_fallback.py`) | Its stream helper sends a closing event; one error-text match updated | 5 |
| `tests/system_tests/` | Live matrix; existing browser tests in Responses mode | 1, 18 |

### 6.4 Documents to update

- **Specs:** `harness/S_04_rails-contract.md` (stop partway, retry rule), `harness/S_05_tools-contract.md` (tool images and files, direct tool-search mode), `harness/S_19_harness-providers.md` and `agent_teams/S_18_harness-interaction-contract.md` (new host capability).
- **User docs:** the English and Chinese LLM and tool guides, `config.md` (new settings), and one runnable example.
- **Feature records:** one F record per roadmap phase, with the live results.

## 7. Compatibility and migration

**Chat mode.** Requests stay equal to PR 1's saved copies, except for these deliberate, tested changes:

| Change | PR | Who notices |
| --- | --- | --- |
| `Model.stream` closes the provider stream when the reader stops | 3 | Every protocol; fewer open connections |
| Chunk merging joins tool-call fragments by item id | 5 | Only Responses chunks carry an item id; Chat fragments keep today's rule |
| Saved reply items are removed from plain-dict histories sent to Chat | 7 | Histories that alternate protocols |
| Browser screenshots reach vision models (today a text placeholder) | 10 | Browser runs on vision models: better answers, more image tokens. Accepted as a bug fix for both modes |
| Other MCP servers keep their images once a browser agent exists (today the browser's patched clients drop them process-wide) | 10 | Agents that mix a browser with other MCP tools |
| Tool-produced files and audio no longer leak base64 into the tool text; they become extracted text or a note | 12 | Tools that return PDFs or audio |

**Responses mode.**

- Requests that failed now succeed on OpenAI (Chat-only settings).
- "Thinking off" now takes effect on DeepSeek, Qwen and GLM, where today the provider's default (thinking on) applies.
- A stream without a closing event becomes an error and is retried. Today it is a finished answer, and a test from #2892 checks that on purpose; the test is inverted. Between PR 5 and PR 15, a break after answer text was shown ends with an error, not a retry (5.7).
- Reasoning is sent back, so long sessions send more input tokens. Turn it off with `reasoning_replay: "off"`.

**Stored data.** Old sessions have no saved reply items. Their turns are rebuilt as today, with no reasoning items, so nothing breaks. Sessions saved after this change carry the new key. Older agent-core versions ignore unknown metadata, so mixed versions keep working.

**Direct use of `OpenAIModelClient` in Responses mode** keeps working through the deprecated hand-off, which warns once.

**Rollback.** Each PR can be reverted on its own, in reverse dependency order. PRs 1, 2, 3, 5 and 10 are bug fixes or tests and stand alone. Turning off the new switches gives today's Responses requests without a revert.

## 8. Verification and pass conditions (F6)

The issue asks for a DeepSeek, GLM and Kimi matrix, proof that Chat is unchanged, tests for broken streams, bad data and huge images, and an end-to-end Browser Use task. The tests stay modest and reuse what exists.

### 8.1 What exists today

- **Browser system tests:** `tests/system_tests/harness/tools/browser_move/test_playwright_runtime.py` and `test_browser_tools.py`, each enabled by `RUN_BROWSER_MOVE_SYSTEM_TESTS=1`. Both ask for the title of `https://example.com` and check the answer isn't empty. They need internet access, Node/npx and `@playwright/mcp@0.0.78`. `test_browser_tools.py` starts the browser MCP server as a separate process, which builds its own model from environment variables.
- **No way to run them in Responses mode yet.** The browser worker never receives `api_mode` (5.3.1). PR 14 adds it, including an environment variable for the separate process.
- **Live LLM config:** `tests/system_tests/llm_config.py` (named endpoints, chosen by `OPENJIUWEN_E2E_MODEL`). Endpoints have no `api_mode` field yet.
- **Unit-test helpers:** `tests/unit_tests/fixtures/mock_llm.py` fakes the model client, `tests/unit_tests/agent/react_agent/_rig.py` scripts agent tests, and Responses tests plug an `httpx.MockTransport` into the transport. `test_openai_request_encoding.py` already captures Chat requests at network level. There is no shared fake server, no saved-request test, and no tool-success benchmark.

### 8.2 Fast checks (every PR, no network)

- **Fake model servers** (`tests/unit_tests/fixtures/fake_llm_servers.py`): small servers that answer in each provider's style, built from each provider's documented stream format and, later, from raw replies saved by the live matrix. Examples: OpenRouter keep-alive lines and `[DONE]`; DeepSeek and GLM `reasoning_text`; Kimi summaries; Qwen arguments only at `output_item.done`. A fault wrapper can cut the stream after N events, end it without the closing event, insert a garbled line, or stall.
- **Chat safety net** (PR 1): saved copies of about 12 Chat setups and 5 ChatGPT-login setups (address, JSON body, non-secret headers), plus a table of which client and address each of about 11 configurations reaches. Any later change to them makes a test fail.
- **Same task under both modes:** one scripted agent task (tool call, image result, final answer) gives the same calls and answer in Chat and Responses mode, and neither request carries the other protocol's keys.
- **Faults:** dropped connection mid-answer; stream without a closing event; garbled and unknown events; keep-alive lines; stall and idle timeout; cancel closes the stream; a drop mid-arguments leaves no half-written tool call in the stored conversation; the retry rule sends exactly the expected number of requests (drop once, drop always, drop after text, refusal not retried).
- **Oversized images** (PR 11): a lowered size limit, a header-only 9000×9000 PNG, oversized bytes, a broken image.

### 8.3 Slow checks (by hand, real keys)

- **Live matrix** (`tests/system_tests/foundation/llm/responses_matrix/`, enabled by `OPENJIUWEN_RESPONSES_MATRIX=1`): every provider × model × mode, one check per ability. Each provider is tested with one current reasoning model and one vision model, named in the expectations file. An expectations file records, per provider and model, whether each check should pass natively, use a planned fallback, or be unsupported, with its source and date. A small request recorder checks that every request went to the expected address.
- **Existing browser tests in Responses mode:** both browser tests run with `RUN_BROWSER_MOVE_SYSTEM_TESTS=1` and the new mode setting. The in-process test also checks that every model request went to `/responses`. These tests don't take screenshots, so the screenshot path is covered by the matrix's "look and act" check (V-08) instead.
- **Tool-success benchmark:** a tool is added after round 1, and the check is that the model calls it with valid arguments.
- **Pass bars:** 4 of 5 runs per feature PR, run by hand, with results in the PR description. At least 18 of 20 runs per provider and scenario before acceptance. The first run of each check records its token use, so the cost of the 20-run pass can be given exactly before it runs.

### 8.4 Verification table

| ID | Scenario | How | Pass condition | Level |
| --- | --- | --- | --- | --- |
| V-01 | Chat and ChatGPT-login requests after each PR | PR 1's saved copies | Equal, except the changes in section 7 | Unit |
| V-02 | Connector move (PR 4) | Saved copies, both clients | No request changes; ChatGPT-login tests pass unedited | Unit |
| V-03 | Address, login header, session headers, ready-made items, native parts (PR 2) | Fake server | Correct address; no `Bearer EMPTY`; session headers only to OpenAI hosts; items and parts kept in order | Unit |
| V-04 | Each Chat-only setting in 5.3.4 as keyword, config extra and inside `extra_body` (PR 6) | Request builder | Expected translation; raw key absent; "tried" fields dropped after one refusal, per model | Unit |
| V-05 | "Thinking off" on DeepSeek, Qwen, GLM, Kimi K3, an OpenAI model before 5.1 (PR 6) | Fake refusals, then live | `effort: "none"` where allowed; nothing for never-off models; one retry if refused; reasoning tokens 0 where turned off | Unit, live |
| V-06 | Three-round tool loop (PR 8) | Fake servers per rule; live per provider | Each earlier reasoning item goes back before its calls, in the shape of 5.4; nothing sealed reaches another host or model; off switch gives today's request | Unit, live |
| V-07 | Tool added after round 1 (PRs 9, 16) | Fake server; live benchmark | Announced in place where supported; full list elsewhere; consecutive requests share the same start; model calls the tool with valid arguments | Unit, live |
| V-08 | "Look and act": a code shown only in a tool's picture must be typed into another tool (PR 11) | Live matrix | Correct code typed, per vision model | Live |
| V-09 | Browser screenshot reaches a vision model (PR 10) | Live repro from the bug report | Model reads the code in the screenshot | Live |
| V-10 | PDF in a tool result and in a user message; audio and video (PR 12) | Fake servers; live where accepted | Native where accepted; extracted text or a note elsewhere; nothing dropped silently | Unit, live |
| V-11 | Broken streams (PRs 5, 15) | Fault wrapper | Error with the right reason; retried up to N; restart notice before each retry; no half-written tool call stored | Unit |
| V-12 | Typed updates (PRs 13, 15, 17) | Provider-style fixtures | Event order holds for every style; with the option off, output unchanged; every started item closed | Unit |
| V-13 | Stop partway (PR 15) | Rail and steer tests | Turn ends cleanly after one model call; no half-written tool call | Unit |
| V-14 | Existing browser tests in Responses mode (PR 18) | `RUN_BROWSER_MOVE_SYSTEM_TESTS=1` | Pass; every model request went to `/responses` | Live |
| V-15 | Provider matrix (PR 18) | Live matrix | 18 of 20 per provider and scenario | Live |

## 9. Risks and known limits

### 9.1 Risks

| Risk | Effect | What we do | How we check |
| --- | --- | --- | --- |
| A provider's documentation is wrong or changes | Wrong rule in the table, for example images refused inside tool results | Only documented behaviour is relied on; every rule that can be refused has a one-retry fallback | V-05 to V-10 |
| A retry after visible output shows text twice | Confusing output in callers that ignore the restart notice | Restart notice to every caller; partial answer never stored; CLI prints one line | V-11 |
| Providers that send no failure event (Qwen, vLLM, reportedly) look like drops | A server-side failure is retried N times | Keep N small, with backoff | V-11 |
| Retried and stopped answers may still be billed | Extra cost | Keep N small; report retries in logs | – |
| Reasoning for all earlier turns | More input tokens on long sessions | Counted in the context budget; one off switch | V-06 |
| OpenAI summaries may need organisation verification | Nothing readable to send after a model switch | Then that reasoning is dropped after a switch, with a log | V-06 |
| Sealed reasoning or base64 leaks into logs or traces | Size and privacy | Success logs drop the saved items; traces show only a summary | Unit tests |
| `effort: "none"` refused with wording the matcher misses | "Thinking off" fails instead of retrying | Matcher learns the known wordings; refusal memory per model | V-05 |
| Moving DashScope image, video and speech generation into the shared helper breaks it unnoticed (no unit tests today) | Regression in image, speech and video generation | Unit tests written before the move | V-02 |
| The existing browser tests don't take screenshots | They prove Responses mode runs, not that the model can see | Screenshot path covered by V-08 and V-09 | – |

### 9.2 Known limits

- DeepSeek and GLM can't announce tools added by code mid-task. Adding tools works but saves nothing. DeepSeek documents in-place loading only for tools the model finds by its own search, on deepseek-flash (5.5).
- Sealed reasoning can't cross providers or models. Only its summary does.
- Mid-conversation system and developer messages are merged into `instructions` and lose their position, as today.
- `thinking_budget` and `thinking.budget_tokens` have no portable Responses equivalent and are dropped with a warning.
- Refusal memory lives in each model client and is never saved. A new client, or a restart, sends a refused setting once more before dropping it again.
- The legacy ReAct agent, model groups and Chat-mode typed updates are not covered (section 2.3).

## 10. Review and revision log

| Date | Reviewer | Topic | Outcome | Changes |
| --- | --- | --- | --- | --- |
| 2026-12-04 | Yu Tao (@yutao), team leader | The whole design, as revised on 4 Dec | Approved. Development has started, so the design moved from proposals to active (in development) | None |

## 11. References and handover

- **Related designs and specs:** no related design. Specs: [harness/S_04 rails contract](../../../specs/harness/S_04_rails-contract.md), [harness/S_05 tools contract](../../../specs/harness/S_05_tools-contract.md), [harness/S_15 CLI and config](../../../specs/harness/S_15_cli-and-config.md), [harness/S_19 harness providers](../../../specs/harness/S_19_harness-providers.md), [agent_teams/S_18 harness interaction contract](../../../specs/agent_teams/S_18_harness-interaction-contract.md).
- **References:** issue #2898 (GitCode #2374), "Agent-core支持response api能力"; the merged Part 1 bug fixes #2513, #2535, #2893, #2892, #2708, #2895, #2970, #2954, #2922, #2930 and #2936; related open PR #2334 (ReActAgent runs a tool call cut off by the output limit).
- **Development handover:**
  - Scope: as in section 2.3.
  - Key decisions: D-01 to D-12 (section 4.2).
  - Open items: O-1 blocks PR 8 and O-2 blocks PR 15 (section 3).
  - Acceptance checks: V-01 to V-15 (section 8.4).
  - Starting order: PRs 1, 2, 3, 5 and 10 first, then PR 4 (section 6.1).
- **Implementation records:** [F_20261215_1306_responses-separate-connector](../../../feature-impl/F_20261215_1306_responses-native-support_responses-separate-connector.md), [F_20261217_0952_responses-shared-building-blocks](../../../feature-impl/F_20261217_0952_responses-native-support_responses-shared-building-blocks.md), [F_20261229_1205_responses-four-abilities](../../../feature-impl/F_20261229_1205_responses-native-support_responses-four-abilities.md).
