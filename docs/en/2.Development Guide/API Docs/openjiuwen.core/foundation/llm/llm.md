# openjiuwen.core.foundation.llm

`openjiuwen.core.foundation.llm` is the unified **large model invocation and management module** in openJiuwen, responsible for:

- Providing `Model` as the unified entry; `client_provider` selects the OpenAI-compatible or Anthropic protocol, and `api_mode="responses"` selects the OpenAI Responses API;
- Defining `BaseModelClient` plus `OpenAIModelClient`, `ResponsesModelClient` and `AnthropicModelClient`; legacy vendor names are aliases, see [LLM Protocol Consolidation](../../../../Basic%20Functions/LLM%20Protocol%20Consolidation.md);
- Providing `JevSystemOneClient` as a standalone lightweight client for System One typed evaluations;
- Providing model request/client configuration (`ModelRequestConfig`, `ModelClientConfig`) and schemas for messages, streaming chunks, tool calls, etc.;
- Providing output parser abstraction (`BaseOutputParser`) and `JsonOutputParser` implementation.

---

## Jev System One typed evaluations

`JevSystemOneClient` calls `POST /v1/systemone` directly. System One accepts a shared `state` plus typed `NoulQuestion`, `ChoiceQuestion`, or `ScoreQuestion` objects and returns typed answers. Because this is not the messages-in/assistant-message-out chat protocol, the client is instantiated directly and is not selected through `Model`, `ModelClientConfig`, or the model-client registry.

```python
import os

from openjiuwen.core.foundation.llm.system_one import JevSystemOneClient, NoulQuestion


async def evaluate_request():
    async with JevSystemOneClient(api_key=os.environ["TYPESAFE_API_KEY"]) as client:
        response = await client.system_one(
            state="I was charged twice. Please help.",
            questions={
                "needs_refund": NoulQuestion(
                    instructions="Is the customer asking for a refund?",
                )
            },
        )
        return response.answers["needs_refund"]
```

The default endpoint is TypeSafe (`https://api.typesafe.ai`) and the default model alias is `jev-latest`. To use OpenRouter's TypeSafe-compatible route, set `api_base="https://openrouter.ai/api"`, `model_name="typesafe/jev-1.13"`, and provide your OpenRouter API key. The client retries documented `429` and `529` responses with backoff.

`endpoint_path` defaults to `/v1/systemone` and is appended to `api_base` without rewriting its prefix. The same typed client also supports OpenRouter Decisions with `api_base="https://openrouter.ai/api/alpha"` and `endpoint_path="/decisions"`. For an existing TypeSafe base ending in `/v1`, set `endpoint_path="/systemone"`. Endpoint overrides must be absolute paths, not origins, query strings or fragments.

Responses are parsed with strict types: boolean or string probabilities are rejected, rather than coerced to numbers. Callers still enforce candidate membership, distribution validity and confidence thresholds. Applications with a shared task deadline can set `max_retries=0` and apply their bounded retry/deadline policy around `system_one`; this avoids nesting the standalone retry loop. Injected HTTP clients remain caller-owned.

---

## class openjiuwen.core.foundation.llm.model.Model

```
class openjiuwen.core.foundation.llm.model.Model(model_client_config: ModelClientConfig, model_config: ModelRequestConfig = None)
```

Unified LLM invocation entry point: selects ModelClient implementation from registry based on `model_client_config.client_provider` and creates an instance, delegating `invoke` and `stream` to that ModelClient.

**Parameters**:

* **model_client_config** (ModelClientConfig): Client configuration (api_key, api_base, client_provider, client_id, etc.). If `None`, raises `JiuWenBaseException`.
* **model_config** (ModelRequestConfig, optional): Model request parameters (model_name, temperature, top_p, max_tokens, stop, etc.). Default value: `None`.

### async invoke(messages: Union[str, List[BaseMessage], List[dict]], *, tools: Union[List[ToolInfo], List[dict], None] = None, temperature: Optional[float] = None, top_p: Optional[float] = None, max_tokens: Optional[int] = None, stop: Union[Optional[str], None] = None, model: str = None, output_parser: Optional[BaseOutputParser] = None, timeout: float = None, **kwargs) -> AssistantMessage

Asynchronously invoke LLM, returning complete assistant message.

**Parameters**:

* **messages** (Union[str, List[BaseMessage], List[dict]]): Input content; can be a single string, BaseMessage list, or serialized dict list.
* **tools** (Union[List[ToolInfo], List[dict], None], optional): Tool list. Default value: `None`.
* **temperature** (float, optional): Sampling temperature, controlling randomness of model output. Value range [0, 1]. Default value: `None`, uses value from model_config.
* **top_p** (float, optional): top_p sampling parameter. Value range [0, 1]. Default value: `None`.
* **max_tokens** (int, optional): Maximum number of tokens to generate. Default value: `None`.
* **stop** (str, optional): Stop sequence. Default value: `None`.
* **model** (str, optional): Model name, takes precedence over model_name in model_config. Default value: `None`.
* **output_parser** (BaseOutputParser, optional): Output parser for parsing model-returned content. Default value: `None`.
* **timeout** (float, optional): Request timeout in seconds. Default value: `None`.
* **kwargs**: Variadic parameters, passed through to ModelClient.

**Returns**:

**AssistantMessage**, assistant reply message, containing fields such as content, tool_calls, usage_metadata.

**Exceptions**:

* **BaseError**: Exception raised when configuration error or model invocation fails.

**Example**:

```python
>>> import os
>>> import asyncio
>>> from openjiuwen.core.foundation.llm import (
>>>     Model,
>>>     ModelRequestConfig,
>>>     ModelClientConfig,
>>>     UserMessage,
>>>     AssistantMessage,
>>> )
>>> 
>>> async def demo_invoke():
>>>     # 1. Construct configuration and Model
>>>     model_config = ModelRequestConfig(
>>>         model_name="your_model_name",
>>>         temperature=0.7,
>>>         max_tokens=1024,
>>>     )
>>>     client_config = ModelClientConfig(
>>>         client_id="my_llm",
>>>         client_provider="OpenAI",
>>>         api_key=os.getenv("OPENAI_API_KEY", "your_api_key"),
>>>         api_base=os.getenv("OPENAI_API_BASE", "your_api_base"),
>>>     )
>>>     model = Model(model_client_config=client_config, model_config=model_config)
>>> 
>>>     # 2. String input invocation
>>>     response: AssistantMessage = await model.invoke("你好，请用一句话介绍你自己。")
>>>     print(response.content)
>>> 
>>> asyncio.run(demo_invoke())
你好！我是一个AI助手，可以帮助你解答问题和完成各种任务。
```

### async stream(messages: Union[str, List[BaseMessage], List[dict]], *, tools: Union[List[ToolInfo], List[dict], None] = None, temperature: Optional[float] = None, top_p: Optional[float] = None, max_tokens: Optional[int] = None, stop: Union[Optional[str], None] = None, model: str = None, output_parser: Optional[BaseOutputParser] = None, timeout: float = None, stream_events: bool = False, **kwargs) -> AsyncIterator[AssistantMessageChunk]

Asynchronously stream LLM invocation, returning assistant messages chunk by chunk.

**Parameters**:

* **messages** (Union[str, List[BaseMessage], List[dict]]): Input content; can be a single string, BaseMessage list, or serialized dict list.
* **tools** (Union[List[ToolInfo], List[dict], None], optional): Tool list. Default value: `None`.
* **temperature** (float, optional): Sampling temperature, controlling randomness of model output. Value range [0, 1]. Default value: `None`, uses value from model_config.
* **top_p** (float, optional): top_p sampling parameter. Value range [0, 1]. Default value: `None`.
* **max_tokens** (int, optional): Maximum number of tokens to generate. Default value: `None`.
* **stop** (str, optional): Stop sequence. Default value: `None`.
* **model** (str, optional): Model name, takes precedence over model_name in model_config. Default value: `None`.
* **output_parser** (BaseOutputParser, optional): Output parser for parsing model-returned content. Default value: `None`.
* **timeout** (float, optional): Request timeout in seconds. Default value: `None`.
* **stream_events** (bool, optional): When `True`, the chunks also carry typed updates (`ModelStreamEvent`), and some chunks hold only updates (`carries_only_stream_events()`): skip them when counting or timing output. OpenAI Responses API mode only; other clients drop it with one warning per model. Default value: `False`.
* **kwargs**: Variadic parameters, passed through to ModelClient.

**Returns**:

**AsyncIterator[AssistantMessageChunk]**, async iterator, yields one `AssistantMessageChunk` each time.

**Exceptions**:

* **BaseError**: Exception raised when configuration error or model invocation fails.

**Example**:

```python
>>> import os
>>> import asyncio
>>> from openjiuwen.core.foundation.llm import (
>>>     Model,
>>>     ModelRequestConfig,
>>>     ModelClientConfig,
>>>     UserMessage,
>>>     AssistantMessage,
>>> )
>>> 
>>> async def demo_stream():
>>>     # 1. Construct configuration and Model
>>>     model_config = ModelRequestConfig(
>>>         model_name="your_model_name",
>>>         temperature=0.7,
>>>         max_tokens=1024,
>>>     )
>>>     client_config = ModelClientConfig(
>>>         client_id="my_llm",
>>>         client_provider="OpenAI",
>>>         api_key=os.getenv("OPENAI_API_KEY", "your_api_key"),
>>>         api_base=os.getenv("OPENAI_API_BASE", "your_api_base"),
>>>     )
>>>     model = Model(model_client_config=client_config, model_config=model_config)
>>> 
>>>     # 2. String input invocation
>>>     async for chunk in model.stream("你好"):
>>>         print(chunk.content, end="")
>>> 
>>> asyncio.run(demo_stream())
你好！有什么我可以帮你的吗？
```

### async generate_image(...) -> ImageGenerationResponse

Generate images (text-to-image or image-to-image). **Note**: Available when `client_provider="DashScope"` or `endpoint_profile="dashscope"`, implemented by `OpenAIModelClient` (by `ResponsesModelClient` with `api_mode="responses"`).

### async generate_speech(...) -> AudioGenerationResponse

Generate speech (text-to-speech). **Note**: Available under the DashScope alias / `endpoint_profile="dashscope"`.

### async generate_video(...) -> VideoGenerationResponse

Generate videos (text-to-video or image-to-video). **Note**: Available under the DashScope alias / `endpoint_profile="dashscope"`.

---

## class openjiuwen.core.foundation.llm.model_clients.base_model_client.BaseModelClient

```
class openjiuwen.core.foundation.llm.model_clients.base_model_client.BaseModelClient(model_config: ModelRequestConfig, model_client_config: ModelClientConfig)
```

Large model client abstract base class. All ModelClient implementations must inherit from this class and implement abstract methods such as `invoke` and `stream`; provides helper methods for message/tool to dict conversion, request parameter construction, etc. Developers can extend custom model clients based on this class.

**Parameters**:

* **model_config** (ModelRequestConfig): Model request parameters (temperature, top_p, model_name, etc.).
* **model_client_config** (ModelClientConfig): Client configuration (api_key, api_base, timeout, verify_ssl, ssl_cert, etc.).

### abstractmethod async invoke(messages: Union[str, List[BaseMessage], List[dict]], *, tools: Union[List[ToolInfo], List[dict], None] = None, temperature: Optional[float] = None, top_p: Optional[float] = None, model: str = None, max_tokens: Optional[int] = None, stop: Union[Optional[str], None] = None, output_parser: Optional[BaseOutputParser] = None, timeout: float = None, **kwargs) -> AssistantMessage

Asynchronously invoke LLM, returning a single complete assistant message. Subclasses must implement this method.

**Parameters**:

* **messages** (Union[str, List[BaseMessage], List[dict]]): Input content; can be a single string, BaseMessage list, or serialized dict list.
* **tools** (Union[List[ToolInfo], List[dict], None], optional): Tool list. Default value: `None`.
* **temperature** (float, optional): Sampling temperature, controlling randomness of model output. Value range [0, 1]. Default value: `None`, uses value from model_config.
* **top_p** (float, optional): top_p sampling parameter. Value range [0, 1]. Default value: `None`.
* **max_tokens** (int, optional): Maximum number of tokens to generate. Default value: `None`.
* **stop** (str, optional): Stop sequence. Default value: `None`.
* **model** (str, optional): Model name, takes precedence over model_name in model_config. Default value: `None`.
* **output_parser** (BaseOutputParser, optional): Output parser for parsing model-returned content. Default value: `None`.
* **timeout** (float, optional): Request timeout in seconds. Default value: `None`.
* **kwargs**: Variadic parameters, passed through to ModelClient.

**Returns**:

**AssistantMessage**, model response message.

### abstractmethod async stream(messages: Union[str, List[BaseMessage], List[dict]], *, tools: Union[List[ToolInfo], List[dict], None] = None, temperature: Optional[float] = None, top_p: Optional[float] = None, model: str = None, max_tokens: Optional[int] = None, stop: Union[Optional[str], None] = None, output_parser: Optional[BaseOutputParser] = None, timeout: float = None, **kwargs) -> AsyncIterator[AssistantMessageChunk]

Asynchronously stream LLM invocation, returning assistant messages chunk by chunk. Subclasses must implement this method.

**Parameters**:

* **messages** (Union[str, List[BaseMessage], List[dict]]): Input content; can be a single string, BaseMessage list, or serialized dict list.
* **tools** (Union[List[ToolInfo], List[dict], None], optional): Tool list. Default value: `None`.
* **temperature** (float, optional): Sampling temperature, controlling randomness of model output. Value range [0, 1]. Default value: `None`, uses value from model_config.
* **top_p** (float, optional): top_p sampling parameter. Value range [0, 1]. Default value: `None`.
* **max_tokens** (int, optional): Maximum number of tokens to generate. Default value: `None`.
* **stop** (str, optional): Stop sequence. Default value: `None`.
* **model** (str, optional): Model name, takes precedence over model_name in model_config. Default value: `None`.
* **output_parser** (BaseOutputParser, optional): Output parser for parsing model-returned content. Default value: `None`.
* **timeout** (float, optional): Request timeout in seconds. Default value: `None`.
* **kwargs**: Variadic parameters, passed through to ModelClient.

**Returns**:

**AsyncIterator[AssistantMessageChunk]**, async iterator of streaming response chunks.

---

## apply_reasoning_plan(params: dict, plan: ReasoningPlan, *, override: bool = False) -> None

The two builders below return a `ReasoningPlan` with SDK parameters, extra request fields and warnings. `apply_reasoning_plan` updates `params` in place. Existing values take precedence unless you pass `override=True`.

---

## build_anthropic_effort_plan(template: str, value: str, *, disabled: bool = False) -> ReasoningPlan

Select the reasoning format required by a custom Anthropic Messages endpoint. Avoid combining a template with other reasoning controls. Skip this call to use server defaults.

* `anthropic` sets `thinking.type=adaptive` and `anthropic-deepseek` sets `thinking.type=enabled`. Both set `output_config.effort` and preserve `output_config.format` supplied at the top level or in `extra_body`.
* `anthropic-zai` sets `thinking.type=enabled` and sends the effort as a top-level `reasoning_effort` field.
* `anthropic-budget` sets `thinking.type=enabled` and converts a decimal string without leading zeros to an integer `thinking.budget_tokens`. The budget must be between 1024 and 999999999 inclusive and below the request's `max_tokens`.
* `anthropic-qwen` only disables thinking. Pass `value="false", disabled=True` to send the top-level boolean `enable_thinking=false`.
* `anthropic-qwen-budget` converts a positive decimal string of up to nine digits without leading zeros to a top-level integer `thinking_budget`. It cannot disable thinking and adds no `thinking` field.

`anthropic`, `anthropic-deepseek`, `anthropic-zai` and `anthropic-budget` accept `value="disabled", disabled=True` to send only `thinking.type=disabled`. Effort labels accept 1–64 ASCII letters, digits, periods, hyphens or underscores. Invalid templates or values raise `MODEL_INVOKE_PARAM_ERROR`.

```python
from openjiuwen.core.foundation.llm import ModelRequestConfig, apply_reasoning_plan, build_anthropic_effort_plan

params = {"model": "my-model"}
apply_reasoning_plan(params, build_anthropic_effort_plan("anthropic", "high"))
config = ModelRequestConfig(**params)
```

---

## build_chat_effort_plan(template: str, value: str, *, disabled: bool = False) -> ReasoningPlan

Select an explicit reasoning format for a custom Chat Completions endpoint. Templates preserve the URL and the API value without model-name inference. Skip this call for server defaults. Avoid combining a template with other reasoning controls.

* `openai`, `openrouter` and `string-thinking` set `reasoning_effort`, `reasoning.effort` and `thinking` respectively. Supply the endpoint's disable value to turn thinking off.
* `deepseek`, `zai`, `qwen` and `together` send both a switch and `reasoning_effort`. With `disabled=True` they send only the switch. Pass `value="disabled"` for the first two and `value="false"` for the last two.
* `vllm` only disables thinking. Pass `value="false", disabled=True` to send `chat_template_kwargs.enable_thinking=false` and keep other `chat_template_kwargs` options from both the top level and `extra_body`. This switch takes precedence over automatic `reasoning` settings on the model.
* `thinking-budget` converts a positive decimal string of up to nine digits without leading zeros to numeric `thinking_budget`. It cannot disable thinking.
* Other values accept 1–64 ASCII letters, digits, periods, hyphens or underscores. Invalid input raises `MODEL_INVOKE_PARAM_ERROR`.

This example produces `{"thinking":{"type":"enabled"},"reasoning_effort":"high"}`.

```python
from openjiuwen.core.foundation.llm import ModelRequestConfig, apply_reasoning_plan, build_chat_effort_plan

params = {"model": "my-model"}
apply_reasoning_plan(params, build_chat_effort_plan("deepseek", "high"))
config = ModelRequestConfig(**params)
```

---

## class openjiuwen.core.foundation.llm.model_clients.openai_model_client.OpenAIModelClient

```
class openjiuwen.core.foundation.llm.model_clients.openai_model_client.OpenAIModelClient(model_config: ModelRequestConfig, model_client_config: ModelClientConfig)
```

Inherits `BaseModelClient`, interfaces with OpenAI-compatible format APIs, uses `ModelClientConfig`'s api_key, api_base, timeout, verify_ssl, ssl_cert, etc.; implements `invoke`, `stream`, supports tool_calls, output_parser.

The client keeps process-wide caches of long-lived HTTP clients, bucketed by `api_key`, `api_base`, `verify_ssl` and `ssl_cert` (in Responses mode, one per event loop), so calls reuse connections. Use `connection_key` to compute a connection identity and `aclose` / `aclose_connections` to close the cached clients; a Responses client of another event loop that is still open is closed on that loop, without waiting for it, and one whose loop has closed is only dropped. With `use_shared_llm_http_client=False`, each call builds its own client and closes it afterwards.

**Parameters**:

* **model_config** (ModelRequestConfig): Model request parameters.
* **model_client_config** (ModelClientConfig): Client configuration.

---

## class openjiuwen.core.foundation.llm.model_clients.responses_model_client.ResponsesModelClient

```
class openjiuwen.core.foundation.llm.model_clients.responses_model_client.ResponsesModelClient(model_config: ModelRequestConfig, model_client_config: ModelClientConfig)
```

Inherits `BaseModelClient`, calls the OpenAI Responses API (`POST {api_base}/responses`); implements `invoke` and `stream`, and supports tool_calls and output_parser. `Model` uses it when `client_provider="OpenAI"` (or a provider name that maps to it) and `api_mode="responses"`; the Anthropic and IntelliRouter clients ignore that mode. Built directly, it needs `api_mode` unset or `"responses"`. It shares `OpenAIModelClient`'s HTTP client cache, offers `generate_image`, `generate_speech` and `generate_video` under the DashScope alias, and doesn't support KV-cache affinity. `OpenAIAccountModelClient` inherits everything below.

An `OpenAIModelClient` with `api_mode="responses"` is deprecated: it hands its calls to this class without its own overrides, so put Responses-mode overrides in a subclass of `ResponsesModelClient`.

A stream that breaks before its closing event (cut off, dropped or garbled) fails with a `MODEL_CALL_FAILED` error caused by `ResponsesStreamInterruptedError`.

With `Model.stream(..., stream_events=True)` the chunks also carry typed updates; see `ModelStreamEvent`.

Each reply keeps the model's output items in `metadata["responses_items"]` (on the message from `invoke`, and on the closing chunk of `stream`). Chat Completions requests and model logs leave the value out.

Later requests send each earlier reply's reasoning back, just before the tool call or text it led to. A sealed copy (`encrypted_content`) goes only to the model that wrote it; elsewhere the readable text goes, in a form the endpoint accepts, and servers not known to take reasoning get nothing. A reasoning request to OpenAI, the ChatGPT login or OpenRouter also asks for a readable summary and the sealed copy, keeping any `reasoning.summary` the caller sets. If the provider refuses a summary the client added, or a sealed copy (one saved under another account, say), the request is sent once more without it (the copy as readable text), and the client remembers that for the model. Token counters count the reasoning sent back. `extensions.responses.reasoning_replay: "off"` stops sending reasoning back and asking for it.

Settings written for Chat Completions are translated:

* **Thinking switches** (`thinking`, `enable_thinking`, `reasoning_effort`, ...) become `reasoning`. The call beats the model config; within each, a `reasoning` dict beats a switch, which beats a `ReasoningConfig`.
* **`max_completion_tokens`** is the output limit when `max_tokens` is not set.
* **Other Chat fields** (`seed`, `logit_bias`, `presence_penalty`, `logprobs`, ...) are sent as given. If the provider refuses one, the request is sent again without it, and it is left out for that model from then on.
* **Never sent:** `n` and the thinking budgets (`thinking_budget`, `thinking.budget_tokens`, ...).

Tools of a type other than `function` (`web_search`, `mcp`, ...) are sent unchanged; whether they work depends on the provider.

On OpenAI's own API, the ChatGPT login and Kimi, a function tool added mid-task goes in an `additional_tools` input item, not the top-level `tools` list, so the cached start of the prompt stays the same. Each reply's `responses_items` notes how its tools were sent (`tool_layout`). A removed or changed tool, a new tool of another type, or a history that no longer matches the notes sends the whole list at the top again. A refused item is retried like a refused Chat field above, with those tools at the top. `extensions.responses.announce_tools: "off"` turns this off.

Tool images (see "Images in tool results" in the tool API docs) go inside their call's `function_call_output` where the endpoint takes them there (OpenAI, the ChatGPT login, OpenRouter, DeepSeek, Kimi, Qwen and MiniMax), and in a user message after the tool results elsewhere. Each image is first fitted to the provider's limits (for OpenAI and the ChatGPT login, also to a 1750-pixel side): shrunk, converted to PNG, or replaced by a short note when it can't be sent. If the provider refuses images inside tool results, the request is sent once more with them in a user message, and the client remembers that for the model. `extensions.responses.tool_image_placement` (`"auto"`, the default, `"inside"` or `"separate"`) sets the layout per model.

Tool files and videos (see "Files, audio and video in tool results" in the tool API docs) go inside their call's `function_call_output` where the provider documents them there: on OpenAI and the ChatGPT login the file types OpenAI lists, on OpenRouter PDFs, and on MiniMax video. In user messages, files go on OpenAI, the ChatGPT login, OpenRouter and GLM; audio on OpenRouter, `qwen3.8-omni-flash` and `gpt-6.3-astra`; and video on OpenRouter, MiniMax and `qwen3.8-omni-flash` (links only). A tool's audio, and its video elsewhere, go the same way, in a user message right after the tool results. Elsewhere, and for a file that can't be read, is empty or is over the provider's limits, the model gets the file's text or a short note. If the provider refuses a tool's audio or video as the request opens (OpenRouter for a model that takes none, OpenAI with `audio_too_large`), the request is sent once more with those clips as notes, and the client remembers that. The ChatGPT login reports `audio_too_large` in the stream, so there it is raised. On Kimi, which takes only base64 images, an image link becomes a note.

`init_model(api_mode=...)` and `ReActAgentConfig.configure_model_client(api_mode=...)` choose the mode; left unset, it is Chat Completions. In Responses mode a GLM Chat Completions base (`.../paas/v4` on `open.bigmodel.cn` or `api.z.ai`) is refused when the client is built, and the error names GLM's Responses base. A 404 or 405 from `/responses` adds a hint to check `api_base`.

**Parameters**:

* **model_config** (ModelRequestConfig): Model request parameters.
* **model_client_config** (ModelClientConfig): Client configuration.

---

## SiliconFlowModelClient (removed)

Use `Model` with `client_provider="SiliconFlow"`. Implementation is the OpenAI-compatible alias.

---

## class openjiuwen.core.foundation.llm.model_clients.openai_account_model_client.OpenAIAccountModelClient

```
class openjiuwen.core.foundation.llm.model_clients.openai_account_model_client.OpenAIAccountModelClient(model_config: ModelRequestConfig, model_client_config: ModelClientConfig)
```

Inherits `ResponsesModelClient`, interfaces with the OpenAI account backend (`chatgpt.com/backend-api/codex`). This provider does not require `api_key` in `ModelClientConfig`; instead, it resolves an access token at request time via `OpenAIAccountAuthManager` from the local OAuth credential store, and refreshes it automatically when it expires. Implements `invoke`, `stream`, and supports tool_calls, output_parser.

The client keeps a process-wide cache of long-lived httpx clients, one per base address, `verify_ssl`, `ssl_cert`, token store (`auth_path`) and event loop, so accounts in different token stores never share a client. The clients keep no cookies, so after another account logs in to the same token store, no cookie of the first account is sent. `connection_key`, `aclose`, `aclose_connections` and `use_shared_llm_http_client` work as on `OpenAIModelClient`. For a config without an auth manager, `aclose_connections` also closes clients built while the default token store resolved to another file (before `OPENJIUWEN_AUTH_FILE` or `OPENJIUWEN_HOME` changed, or a relative path under another working directory).

**Parameters**:

* **model_config** (ModelRequestConfig): Model request parameters.
* **model_client_config** (ModelClientConfig): Client configuration; `client_provider` must be `"OpenAIAccount"`, and `api_key` may be omitted.

---

## DashScopeModelClient (removed)

Use `Model` with `client_provider="DashScope"`. Multimodal APIs are on `OpenAIModelClient` (on `ResponsesModelClient` with `api_mode="responses"`) under that alias.

---
## class openjiuwen.core.foundation.llm.schema.config.ProviderType

Defines supported model provider types.

* **OpenAI**: Represents OpenAI provider.
* **OpenAIAccount**: Represents the provider that connects using OpenAI account OAuth credentials, requiring no `api_key`.
* **SiliconFlow**: Represents SiliconFlow provider.

---

## class openjiuwen.core.foundation.llm.schema.config.ModelClientConfig

Client configuration data class.

* **client_id** (str): Unique client identifier for registration in Runner. Default value: automatically generated by `uuid.uuid4()`.
* **client_provider** (Union[ProviderType, str]): Provider identifier. Enum values: `OpenAI`, `OpenAIAccount`, `SiliconFlow`.
* **api_key** (str): API key. Optional when `client_provider` is `OpenAIAccount` (default value: `""`); required for every other built-in provider.
* **api_base** (str): API base URL. Required for every built-in provider, including `OpenAIAccount`; never auto-filled with a default.
* **timeout** (float): Request timeout in seconds. Value range greater than 0. Default value: `60.0`.
* **max_retries** (int): Maximum retry count. Default value: `3`.
* **verify_ssl** (bool): Whether to verify SSL certificate. Default value: `True`.
* **ssl_cert** (str, optional): Additional PEM CA bundle under `SAFE_CERT_DIR`. When omitted, verification uses the system trust store.

---

## class openjiuwen.core.foundation.llm.schema.config.ModelRequestConfig

Model parameter configuration data class for a single request.

* **model_name** (str): Model name (alias `model`). Default value: `""`.
* **temperature** (float): Temperature parameter, controlling output randomness. Value range [0, 1]. Default value: `0.95`.
* **top_p** (float): top_p sampling parameter. Value range [0, 1]. Default value: `0.95`.
* **max_tokens** (int, optional): Maximum number of tokens to generate. Default value: `None`.
* **stop** (str, optional): Stop sequence. Default value: `None`.

---

## class openjiuwen.core.foundation.llm.schema.message.BaseMessage

Message base class.

* **role** (str): Message role.
* **content** (Union[str, List[Union[str, dict]]]): Message content. Default value: `""`.
* **name** (str, optional): Message sender name. Default value: `None`.

---

## class openjiuwen.core.foundation.llm.schema.message.UserMessage

User message, inheriting from `BaseMessage`.

* **role** (str): Fixed as `"user"`.

---

## class openjiuwen.core.foundation.llm.schema.message.SystemMessage

System message, inheriting from `BaseMessage`.

* **role** (str): Fixed as `"system"`.

---

## class openjiuwen.core.foundation.llm.schema.message.AssistantMessage

Assistant message, inheriting from `BaseMessage`.

* **role** (str): Fixed as `"assistant"`.
* **tool_calls** (List[ToolCall], optional): Tool call list. Default value: `None`.
* **usage_metadata** (UsageMetadata, optional): Usage metadata. Default value: `None`.
* **finish_reason** (str): Completion reason, can be `"stop"` or `"tool_calls"`. Default value: `"null"`.
* **parser_content** (Any, optional): Content processed by parser. Default value: `None`.
* **reasoning_content** (str, optional): Reasoning content (supported by some models). Default value: `None`.

---

## class openjiuwen.core.foundation.llm.schema.message.ToolMessage

Tool message, inheriting from `BaseMessage`.

* **role** (str): Fixed as `"tool"`.
* **tool_call_id** (str): Corresponding tool call ID.

---

## class openjiuwen.core.foundation.llm.schema.message.UsageMetadata

Metadata.

* **code** (int): Response status code. Default value: `0`.
* **err_msg** (str): Error message. Default value: `""`.
* **prompt** (str): Prompt. Default value: `""`.
* **task_id** (str): Task ID. Default value: `""`.
* **model_name** (str): Model name. Default value: `""`.
* **total_latency** (float): Total latency. Default value: `0.0`.
* **first_token_time** (str): First token time. Default value: `""`.
* **request_start_time** (str): Request start time. Default value: `""`.
* **input_tokens** (int): Input token count. Default value: `0`.
* **output_tokens** (int): Output token count. Default value: `0`.
* **total_tokens** (int): Total token count. Default value: `0`.
* **cache_tokens** (int): Cache token count. Default value: `0`.

---

## class openjiuwen.core.foundation.llm.schema.message_chunk.BaseMessageChunk

Message chunk base class, inheriting from `BaseMessage`, supports content merge operations (string or list concatenation).

---

## class openjiuwen.core.foundation.llm.schema.message_chunk.AssistantMessageChunk

Streaming chunk of assistant message, inheriting from `AssistantMessage` and `BaseMessageChunk`. Supports merging with another `AssistantMessageChunk` (content, tool_calls merge fragments by id, usage_metadata, finish_reason, etc. take the latter or merge).

`stream_events` (tuple[ModelStreamEvent, ...]) holds the typed updates a caller asked for with `Model.stream(stream_events=True)`. It is left out of `model_dump()` and `repr`, and merging chunks with `+` drops it. `carries_only_stream_events()` returns `True` for a chunk that holds updates and nothing else.

---

## class openjiuwen.core.foundation.llm.schema.stream_event.ModelStreamEvent

A typed stream update (frozen, but a `provider_event` update can't be hashed). With `Model.stream(..., stream_events=True)`, a provider event's updates ride on its chunk, in `AssistantMessageChunk.stream_events`; an event that adds no text, reasoning or tool call gets a chunk that holds only updates. Such chunks don't count as output for the stream timeouts, and traces skip them. The chunks' other fields are the same as without the option.

The updates carry the provider's output as received: an `LLM_STREAM_OUTPUT` transform that changes a chunk's text must also change or drop its deltas, and one that builds a new chunk from `model_dump()` must copy `stream_events` over.

* **kind** (ModelStreamEventKind): What happened; see below.
* **response_id**, **model** (str, optional): The response's id and model.
* **item_id**, **item_type**, **output_index** (optional): The output item an item update belongs to. A function call also has **call_id**, **name** and **tool_call_index** (the `ToolCall.index` of its chunks).
* **delta** (str): The text a delta adds; **refusal** (bool) marks refusal text.
* **part** (`text` or `summary`), **part_index** (int, optional): Where a reasoning delta comes from.
* **status**, **reason**, **message** (str, optional): The item's or response's status, the incomplete or failure reason, and the error's message.
* **open_item_ids** (tuple[str, ...]): The items started but not done when the stream failed.
* **event_type**, **data**: For `provider_event`, the event's type and the event as received.

`ModelStreamEventKind` values, in the order they come:

* `response_started`, once.
* For each output item:
  * `item_started`.
  * Its `reasoning_delta`, `text_delta` or `arguments_delta` updates. Text, reasoning or arguments that arrive only when the item closes, or only in the closing event's output list, come as one delta, so the joined deltas equal what the merged chunks hold.
  * `item_done`, with the item's status, not its content.
* Last, one closing update:
  * `response_done`, on the chunk of `response.completed` or `response.incomplete`.
  * `response_failed` (`response.failed`, `error` or `response.cancelled`) or `stream_interrupted` (with the `reason` of `ResponsesStreamInterruptedError`), on a chunk of its own once the error is reported (the `LLM_CALL_ERROR` callback and the error log). Then the error is raised; a reader that stops at this update gets no exception.

A `Model.stream` timeout, or a reader that stops early, ends with no closing update. `provider_event` carries, in stream order, the events the parser doesn't read, such as `response.metadata` and hosted-tool events; `content_part.*`, `reasoning_summary_part.*` and the `.done` events of text, reasoning and arguments give no update.

---

## class openjiuwen.core.foundation.llm.schema.tool_call.ToolCall

Single tool call data class.

* **id** (str, optional): Tool call ID.
* **type** (str): Tool call type.
* **name** (str): Tool name.
* **arguments** (str): Tool arguments (JSON string).
* **index** (int, optional): Tool call index, for distinguishing multiple tool calls. Default value: `None`.
* **response_item_id** (str, optional): Provider response item ID, used by protocols that distinguish response item IDs from tool call IDs. Default value: `None`.

---

## class openjiuwen.core.foundation.llm.schema.generation_response.GenerationResponse

```
class openjiuwen.core.foundation.llm.schema.generation_response.GenerationResponse()
```

Generation response base class, parent class for all generation response types (image, audio, video).

**Fields**:

* **model** (str, optional): Model name used for generation. Default value: `None`.

---

## class openjiuwen.core.foundation.llm.schema.generation_response.ImageGenerationResponse

```
class openjiuwen.core.foundation.llm.schema.generation_response.ImageGenerationResponse()
```

Image generation response class, inherits from `GenerationResponse`. Used to return results from image generation API.

**Fields**:

* **images** (List[str]): List of generated image URLs. Default value: `None`.
* **images_base64** (List[str]): List of Base64-encoded images. Default value: `None`.
* **created** (int, optional): Creation timestamp. Default value: `None`.

**Configuration**:

* **model_config**: `ConfigDict(arbitrary_types_allowed=True)`, allows using arbitrary types (such as bytes and other non-standard types).

**Example**:

```python
>>> from openjiuwen.core.foundation.llm.schema.generation_response import ImageGenerationResponse
>>>
>>> response = ImageGenerationResponse(
>>>     model="qwen-image-max",
>>>     images=["https://example.com/image1.jpg"],
>>>     created=1704038400
>>> )
>>> print(response.model)
qwen-image-max
>>> print(response.images[0])
https://example.com/image1.jpg
```

---

## class openjiuwen.core.foundation.llm.schema.generation_response.AudioGenerationResponse

```
class openjiuwen.core.foundation.llm.schema.generation_response.AudioGenerationResponse()
```

Audio/speech generation response class, inherits from `GenerationResponse`. Used to return results from speech synthesis API.

**Fields**:

* **audio_url** (str, optional): URL of the generated audio. Default value: `None`.
* **audio_data** (bytes, optional): Binary audio data. Default value: `None`.
* **duration** (float, optional): Audio duration in seconds. Default value: `None`.
* **format** (str, optional): Audio format (e.g., `"mp3"`, `"wav"`, etc.). Default value: `"mp3"`.

**Configuration**:

* **model_config**: `ConfigDict(arbitrary_types_allowed=True)`, allows using arbitrary types (such as bytes and other non-standard types).

**Example**:

```python
>>> from openjiuwen.core.foundation.llm.schema.generation_response import AudioGenerationResponse
>>>
>>> response = AudioGenerationResponse(
>>>     model="qwen3-tts-flash",
>>>     audio_url="https://example.com/audio1.mp3",
>>>     duration=3.5,
>>>     format="mp3"
>>> )
>>> print(response.duration)
3.5
>>> print(response.format)
mp3
```

---

## class openjiuwen.core.foundation.llm.schema.generation_response.VideoGenerationResponse

```
class openjiuwen.core.foundation.llm.schema.generation_response.VideoGenerationResponse()
```

Video generation response class, inherits from `GenerationResponse`. Used to return results from video generation API.

**Fields**:

* **video_url** (str, optional): URL of the generated video. Default value: `None`.
* **video_data** (bytes, optional): Binary video data. Default value: `None`.
* **duration** (float, optional): Video duration in seconds. Default value: `None`.
* **resolution** (str, optional): Video resolution (e.g., `"1920x1080"`). Default value: `None`.
* **format** (str, optional): Video format (e.g., `"mp4"`, `"avi"`, etc.). Default value: `"mp4"`.

**Configuration**:

* **model_config**: `ConfigDict(arbitrary_types_allowed=True)`, allows using arbitrary types (such as bytes and other non-standard types).

**Example**:

```python
>>> from openjiuwen.core.foundation.llm.schema.generation_response import VideoGenerationResponse
>>>
>>> response = VideoGenerationResponse(
>>>     model="wan2.6-t2v",
>>>     video_url="https://example.com/video1.mp4",
>>>     duration=5.0,
>>>     resolution="1280*720",
>>>     format="mp4"
>>> )
>>> print(response.duration)
5.0
>>> print(response.resolution)
1280*720
```

---

## class openjiuwen.core.foundation.llm.output_parsers.output_parser.BaseOutputParser

Output parser abstract base class. Developers can implement custom output parsers based on this class.

### abstractmethod async parse(inputs) -> Any

Asynchronously parse LLM output.

**Parameters**:

* **inputs**: AssistantMessage or its content string.

**Returns**:

Parsed result.

### abstractmethod async stream_parse(streaming_inputs: AsyncIterator) -> AsyncIterator[Any]

Asynchronously stream parse LLM output.

**Parameters**:

* **streaming_inputs** (AsyncIterator): AsyncIterator[AssistantMessageChunk] streaming input.

**Returns**:

**AsyncIterator[Any]**, async iterator of parsed result fragments.

---

## class openjiuwen.core.foundation.llm.output_parsers.json_output_parser.JsonOutputParser

JSON output parser, inheriting from `BaseOutputParser`. Extracts `` ```json ... ``` `` code blocks from AssistantMessage or string and parses as JSON object; supports streaming parsing.

### async parse(llm_output: Union[str, AssistantMessage]) -> Any

Parse JSON content from LLM output.

**Parameters**:

* **llm_output** (Union[str, AssistantMessage]): LLM output, can be string or AssistantMessage.

**Returns**:

Parsed JSON object, returns `None` on parse failure.

### async stream_parse(streaming_inputs: AsyncIterator[Union[str, AssistantMessageChunk]]) -> AsyncIterator[Optional[Dict[str, Any]]]

Stream parse JSON content.

**Parameters**:

* **streaming_inputs** (AsyncIterator): Streaming input.

**Returns**:

**AsyncIterator[Optional[Dict[str, Any]]]**, async iterator of parsed results.

---

> **Note**: `model_client_config` cannot be `None`; `client_provider` currently supports `"OpenAI"`, `"SiliconFlow"`, other values will raise an exception and prompt supported types. Unpassed `temperature`, `top_p`, `max_tokens`, `stop`, etc. will use default values from `model_config`.
