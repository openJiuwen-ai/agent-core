---
id: B_20261127_1146_browser-screenshots-reach-model
title: Browser screenshots never reached vision models
type: B
author: AlbertYulius
modules:
  - openjiuwen/harness/tools/browser_move
  - openjiuwen/harness/rails
  - openjiuwen/harness/subagents
  - openjiuwen/core/single_agent
  - openjiuwen/core/foundation/tool
  - openjiuwen/core/foundation/llm
files:
  - openjiuwen/harness/tools/browser_move/clients/result_content.py
  - openjiuwen/harness/tools/browser_move/clients/stdio_client.py
  - openjiuwen/harness/tools/browser_move/clients/streamable_http_client.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/agents.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/browser_working_context.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/config.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/runtime_tools.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/service.py
  - openjiuwen/harness/rails/multimodal_context_summarizer_rail.py
  - openjiuwen/harness/subagents/browser_agent.py
  - openjiuwen/core/single_agent/agents/react_agent.py
  - openjiuwen/core/foundation/tool/base.py
  - openjiuwen/core/foundation/llm/schema/message.py
  - openjiuwen/core/foundation/llm/__init__.py
  - tests/unit_tests/harness/tools/browser_move/test_config.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_runtime_tools.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_runtime_rail.py
  - tests/unit_tests/harness/tools/browser_move/test_create_browser_agent.py
  - tests/unit_tests/harness/tools/browser_move/test_service.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_worker_allowlist.py
  - tests/unit_tests/harness/test_deep_agent_terminal_stream.py
  - tests/unit_tests/harness/rails/test_multimodal_context_summarizer_rail.py
  - tests/unit_tests/agent/react_agent/test_multimodal_tool_results.py
  - tests/unit_tests/core/foundation/tool/test_tool_render_for_llm.py
designs: []
design_note: No design covers this fix. The bug was found while planning the Responses API work (issue #2898), and it is fixed on its own.
---

# Browser screenshots never reached vision models

## Symptom and impact

The browser agent (`create_browser_agent`) offers `browser_take_screenshot` to vision models.
The tool ran, and Playwright MCP saved a correct PNG. But the model never got the image.
The tool message held only `[binary content: image/png]`, and the next request had no image part.
Asked to read a code that appears only inside an image, the model answered "I cannot see the image".

Seen live (OpenRouter, `openai/gpt-5.6-luna`, Chat mode):
3 runs out of 3 reproduced it. Related: #2084 (images lost through `tool_call`, fixed by #2085)
and #543 (open feature: let the browser read images in web pages).

Side effect: the browser MCP clients replace the core MCP clients for every stdio and
streamable-HTTP server in the process. So once a browser agent existed, other MCP servers
that set `include_image_content=True` lost their images too.

## Design link and current contract

No design covers this fix: the bug was found while planning the Responses API work (issue #2898),
and it is fixed on its own.
The contracts that apply are `S_05` invariant 11 (tool text comes from `render_for_llm`;
images travel in `multimodal`), `S_04` invariant 13 (screenshot archive rail) and `S_18`
invariant 6 (browser agent wiring). All three are updated in this change.

## Root cause and fix

Four separate causes. Each one alone was enough to lose the image.

1. **The browser MCP clients turned images into text.** `BrowserMoveStdioClient.call_tool` and
   `BrowserMoveStreamableHttpClient.call_tool` had their own result loop that wrote
   `[binary content: <mime>]` and ignored `include_image_content`.
   Fix: both now call `extract_browser_mcp_tool_result` (`clients/result_content.py`), which uses
   the shared `extract_mcp_tool_result_content`, like the core clients. Two browser rules stay:
   audio and other non-image binary blocks are still written as `[binary content: <mime>]`, and
   resource links as their URI, so their data never reaches the model as base64 text.
   Their retry, reconnect and timeout handling is unchanged.
2. **The Playwright MCP config did not ask for images.** `build_playwright_mcp_config` left
   `include_image_content` at `False`. Fix: set it to `True`. Images still go only to models that
   accept them: the browser DeepAgent offers `browser_take_screenshot` (the only Playwright tool
   that returns an image) only to such models, and `BrowserService` runs its worker agent (the one
   `browser_task` starts, which has no rail) with images allowed only for them. For other models
   the clients write the core placeholder, as for any server without the flag.
3. **The rail hid the image from the agent.** `BrowserRuntimeRail._normalize_tool_result`
   unwraps the result to its `data` dict, and `ReActAgent._iter_multimodal_image_items` only read
   `tool_result.data`. Fix: the collector also reads a plain dict that carries `multimodal`.
   `Tool.render_for_llm` renders such a dict without the images, so base64 is not sent as text.
4. **The rail checked image support on the wrong agent.** The tool list used the browser
   DeepAgent (True), but the system prompt and the batch-screenshot check used `ctx.agent`, which
   in model and tool hooks is the inner ReActAgent with no `deep_config` (False). So vision models
   were told not to take screenshots while being offered the tool. Fix: `before_invoke` (which runs
   on the DeepAgent) decides image support once per run. The tool list, the system prompt, the
   batch-screenshot check and the worker agent all use that answer.

More changes keep the fix from wasting context or misleading the model:

- `BrowserRuntimeRail.after_tool_call` takes `multimodal` out of the result while it writes the
  tool message text, receipts and evidence, and puts it back at the end (in a new dict), also when
  that work fails. Without this, the 18,176-character base64 image was also sent as tool text.
- `browser_batch_interact` no longer offers a screenshot step, because a batch step never shows its
  image to the model. A step with `op=screenshot` is still refused for every model, and a vision model
  is told to call `browser_take_screenshot` when the run offers it.
- `create_browser_agent` adds the existing `MultimodalContextSummarizerRail` (keeps the 3 latest
  screenshots as images), unless the caller already passes one. It uses the new
  `tool_images_only` option, so it archives only tool-result images, never images the user sent
  with the task.
- ReActAgent marks the user message that carries tool-result images as framework-made (origin
  `harness_internal`, source kind `tool_result_images`). Without the mark, the browser rail took its
  caption ("Image loaded from mcp: browser_take_screenshot") for a new user request on a later model
  turn, reset the task and dropped its evidence; ReActAgent's own observation recovery also started a
  new turn there. The browser task picker and the summarizer rail now check the mark, not the caption.
- A screenshot the model was shown counts as task evidence (`screenshot_observation`: the page URL
  and a hash of the image data). Before, an answer read only from a screenshot ended as `partial`
  (`no_task_observation`). This is a deliberate choice: what the model saw in a screenshot is as much
  an observation as page text. Delivery and evidence stay separate: every valid image still goes to
  the model, but only a successful capture by this browser's own screenshot tool, whose receipt says it
  ran, with at least one image the model receives, counts. The screenshot result names no page, so the
  rail asks Playwright once for the current tab (`browser_tabs` list) and records that URL: the last
  page seen before can be stale after a same-tab redirect, or empty. A failed capture's diagnostic
  image, a capture that did not run, an image from another tool, a result with no valid image, a
  screenshot that Playwright only saved to a file, and a capture whose tab can't be looked up count for
  nothing. A redirect in the moment between the capture and the lookup can still give the wrong URL.
- The system prompt and the batch-screenshot refusal name `browser_take_screenshot` only when this
  run's tool list offers it. The worker's prompt tells it to leave out `filename` when it needs to see
  the page.

Considered and not chosen:

- Keep the `McpToolResult` wrapper inside the rail instead of changing the core collector.
  The rail reads and rewrites the result as a dict in many places, so that change would be
  much larger and riskier. Reading a plain dict in the collector is a one-line change.
- Switch `include_image_content` on the shared MCP client per run. Browser agents with the same
  browser key share one Playwright MCP client, so one agent's answer would change another's. The
  worker's answer travels in a context variable that `BrowserService` sets around the worker run.
- Hide `browser_take_screenshot` from the worker of a model without image support. The worker can
  save screenshots as files for the caller; it keeps that, and only the image stays out.

Behaviour changes worth knowing:

- Text from the browser MCP clients now matches the core clients, apart from the two browser rules
  above (audio and other non-image data stay `[binary content: <mime>]`; resource links stay their
  URI). What changes:
  - blocks are joined with a blank line instead of a single newline;
  - images become `[image content: <mime>, N base64 chars]` when images are off (N is the length of
    the base64 data; the data itself is not included);
  - embedded resources are written as a dict instead of the block's repr (their blob was in the text
    before and still is; file input is planned in the Responses API work, issue #2898);
  - the streamable-HTTP client now reports MCP `isError` results as failures (the stdio client
    already did).
- `Tool.render_for_llm` and the image collector change for every tool, not only the browser: a tool
  that returns a plain dict with a `multimodal` list now has its images sent to the model, and its
  text rendered without them. No shipped tool returns such a dict today.
- Tool-result image messages carry origin and source-kind metadata, for every agent. Code that looks
  for user turns sees them as framework messages.
- An answer read from a screenshot the model saw can now end as `completed`.
- Vision models now get real screenshots, which costs image tokens.

## Regression evidence and scope

- New unit tests, one or more per cause. Without the source changes, 31 of the 38 new test cases
  fail. The 7 that pass are guards: a caller's own summarizer rail is used as is, a lone audio block
  or resource link from another MCP server still gives the same short text as before, and a result
  with no valid image or a file-only save gives no screenshot evidence. With only the screenshot
  evidence code undone (`runtime.py` from before the review fixes of 8 Dec), all 7 evidence cases fail;
  the successful screenshot and the file-only save pass.
  - `test_config.py`: both clients, the config flag, the per-run image switch, audio and resource
    links;
  - `test_browser_runtime_tools.py`: config → client → `MCPTool` → rail → collector; the batch tool
    offers no screenshot step;
  - `test_browser_runtime_rail.py`: image support decided on the DeepAgent and used by the model and
    tool hooks; batch screenshots refused; no base64 in tool text; images restored when the rail fails;
    the screenshot tool named only when the run offers it;
  - `test_deep_agent_terminal_stream.py`: the real browser rail under TaskTool, with the real MCP result
    conversion, takes two screenshots and answers; the later model turns keep the task and the
    screenshot evidence, and the parent receives the answer with status `completed`. After a same-tab
    redirect, and for a first-action screenshot, the evidence names the tab current at the capture. A
    failed capture, a capture that did not run, a failed tab lookup, another tool's image, a result with
    no valid image and a file-only save give no screenshot evidence and end as `partial`, while the model
    still gets the images among them;
  - `test_browser_worker_allowlist.py`: the worker's prompt leaves out `filename` to see the page;
  - `test_service.py`: the worker gets images only with image support;
  - `test_create_browser_agent.py` and `test_multimodal_context_summarizer_rail.py`: summarizer rail;
    the user's task photo is kept, whatever its text says;
  - `test_multimodal_tool_results.py`: images read from a plain dict; the tool-image message does not
    start a new turn;
  - `test_tool_render_for_llm.py`: a plain dict rendered without images.
- Test run over the browser_move, react_agent, core tool and core LLM folders, plus the render,
  summarizer, CUA, progressive tool and terminal stream tests: 3189 passed, 77 skipped. It covers every new and
  changed test.
- Live run with this change (OpenRouter, `openai/gpt-5.6-luna` declared with
  `supports_vision=True`, Chat mode; a local page whose only content is a PNG of the code `K7Q-42M`): every agent request said the model can inspect images and offered
  `browser_take_screenshot`; the request after the screenshot had 1 image part; the screenshot tool
  text (456 characters) had no base64; the model answered `K7Q-42M`. The parent received
  status `completed` (`worker_completed_with_observations`), with the screenshot among the observations.
- Not verified:
  - Responses mode: the browser agent cannot be switched to it yet. The image was lost before any
    request was built, so the result should be the same;
  - the streamable-HTTP client against a real server (unit tests only);
  - the worker that `browser_task` starts, in a live run (unit tests only);
  - the separate browser runtime MCP server (`build_browser_runtime_mcp_config`), whose configs
    still leave `include_image_content` off.

## Error-prevention patterns and synced docs

Four separate patterns, each recorded in a spec:

1. **A rail that rewrites a tool result must keep images out of its text, but not hide them from the
   agent.** Take `multimodal` out of everything the rail writes as text (tool message, receipts,
   evidence), and hand it back afterwards. Recorded in `S_05` invariant 11.
2. **A rail must not read the DeepAgent's settings from `ctx.agent` in model or tool hooks.** There
   `ctx.agent` is the inner ReActAgent, which has no `deep_config`. Decide in `before_invoke`, which
   runs on the DeepAgent, and reuse the answer. An agent the rail does not cover, such as the browser
   worker, must get the same answer another way. Recorded in `S_18` invariant 6.
3. **The browser MCP clients must convert results exactly like the core clients**, apart from the two
   documented browser rules, because they replace the core clients for every MCP server in the
   process. Recorded in `S_18` invariant 6.
4. **A message the framework adds must say so in its metadata, and code that looks for the user's
   request must check that, not caption text.** ReActAgent's tool-image message carries origin
   `harness_internal` and source kind `tool_result_images`. Recorded in `S_05` invariant 11.

Also updated: `S_04` invariant 13 (the summarizer rail's `tool_images_only` option) and the browser
agent API docs (en and zh).

## Follow-ups and known limits

- Folding images into the tool result itself, recording which call made each image, and real audio
  and file input for MCP results are planned in the Responses API work (issue #2898).
- If the model passes `filename` to `browser_take_screenshot`, Playwright MCP saves the file and
  returns no image (seen in `@playwright/mcp@0.0.78`), and that screenshot counts as no evidence. The
  worker's prompt tells it to leave out `filename` when it needs to see the page; the browser agent's
  own prompt never asks for one.
- The browser runtime MCP server configs in `browser_tools.py` do not set `include_image_content`.
  They are a separate path and were left unchanged.
