# Connect to LLM

## Malformed Unicode in messages

For OpenAI-compatible Chat Completions, `invoke` and `stream` reuse the shared request sanitizer to replace isolated UTF-16 surrogate halves with U+FFFD and combine valid surrogate pairs. Message content, tool arguments and request options are normalized without modifying the caller's messages or stored history.

Local encoding or JSON serialization failures during SDK HTTP request construction raise `MODEL_INVOKE_PARAM_ERROR` (181004), retain the original cause, and set `details.stage=request_encoding`. Provider failures and response parsing errors retain their existing model-call error handling. Default file logs use `backslashreplace` to retain unencodable surrogate characters as escapes such as `\ud83d` instead of dropping the error record.

Different models have their own strengths in reasoning ability, conversational fluency, and multi-turn interaction. Users can flexibly choose the most suitable model based on specific application scenarios—for example, selecting a model with stronger reasoning for complex logical tasks, or a model with more natural interaction for a smoother conversational experience.

openJiuwen provides a unified **model client + configuration** system through `openjiuwen.core.foundation.llm`. The recommended integration approach is:

- Use `ModelClientConfig` to describe "how to connect to the model service" (client_provider/api_base/api_key/custom_headers/SSL, etc.);
- Use `ModelRequestConfig` to describe "which model to use for this call + call parameters" (model/temperature/top_p, etc.);
- Use the unified entry class `Model`, and call via `invoke/stream`. The framework picks a protocol implementation from `client_provider`: OpenAI-compatible or Anthropic. Legacy vendor names stay valid as aliases.

## Using Model to Call Models

### Initialize the Model

Taking SiliconFlow vendor's model integration as an example:

```python
from openjiuwen.core.foundation.llm import (
    Model,
    ModelClientConfig,
    ModelRequestConfig,
)

# 1. Configure client connection information (client_provider/api_base/api_key, etc.)
model_client_config = ModelClientConfig(
    client_provider="SiliconFlow",              # Model provider identifier; the framework picks a protocol from this value
    api_base="https://api.siliconflow.cn/v1",   # Model service URL
    api_key="sk-****************************",  # Authentication Token
    custom_headers={                            # Optional: inject custom headers for OpenAI-compatible requests
        "Token": "tenant-token",
        "UserID": "user-a",
    },
    verify_ssl=False                            # SSL verification disabled in example, recommended to enable in production
)

# 2. Configure the model and parameters for this request
model_request_config = ModelRequestConfig(
    model="Qwen/Qwen3-32B",     # Specific model name, determined by the list of models supported by the server
    temperature=0.7,
    top_p=0.9,
)

# 3. Create unified model entry
model = Model(
    model_client_config=model_client_config,
    model_config=model_request_config,
)
```

> **Note**
> - Users need to register accounts on SiliconFlow or OpenAI vendor websites to obtain available model `api_key` and model invocation URL address `api_base`.
> - `client_provider` currently has built-in support for the `ProviderType` values `OpenAI`, `OpenAIAccount`, `OpenRouter`, `Anthropic`, `SiliconFlow`, `DashScope`, `DeepSeek`, `AscendAffinity`, and `IntelliRouter`. Protocol implementations are OpenAI-compatible and Anthropic. `DeepSeek`, `OpenRouter`, `SiliconFlow`, `DashScope`, and `AscendAffinity` are aliases mapped to `endpoint_profile` / `extensions` when a client is created. See [LLM Protocol Consolidation](LLM%20Protocol%20Consolidation.md).

### Sign In with OpenAI Account OAuth

In addition to `api_key`-based access, `client_provider` also supports `OpenAIAccount`: this connects using OAuth credentials from an OpenAI account, so no `api_key` needs to be configured in `ModelClientConfig`. The framework resolves an access token from the local credential store at call time and automatically refreshes it before it expires.

Before first use, you need to complete a device-code login once. The resulting credentials are saved to a local credential file (default path `~/.openjiuwen/auth.json`, configurable via the `OPENJIUWEN_AUTH_FILE` environment variable):

```python
from openjiuwen.extensions.external_provider.openai_auth import OpenAIAccountAuthManager

manager = OpenAIAccountAuthManager()


def on_device_code(device_code):
    print(f"Open this URL in your browser: {device_code.verification_uri}")
    print(f"Then enter this code: {device_code.user_code}")


manager.login_with_device_code(on_device_code=on_device_code)
```

You can also run the command-line script directly to log in, check login status, or log out:

```bash
python -m openjiuwen.extensions.external_provider.openai_auth.openai_account_login login
python -m openjiuwen.extensions.external_provider.openai_auth.openai_account_login status
python -m openjiuwen.extensions.external_provider.openai_auth.openai_account_login logout
```

Once signed in, you can create a model client just like with any other vendor:

```python
from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig

model_client_config = ModelClientConfig(
    client_provider="OpenAIAccount",                     # Sign in with OpenAI account OAuth, no api_key required
    api_base="https://chatgpt.com/backend-api/codex",     # Required: OpenAI account backend address
)

model_request_config = ModelRequestConfig(
    model="gpt-5.5",
)

model = Model(
    model_client_config=model_client_config,
    model_config=model_request_config,
)
```

> **Note**
> - `ModelClientConfig` validation only requires `api_key` for providers other than `OpenAIAccount`. However, `api_base` is required for every built-in provider, including `OpenAIAccount` — it is never auto-filled, and omitting it raises an error as soon as `ModelClientConfig` is constructed.
> - The address used above matches the built-in default used by `OpenAIAccountAuthManager` / `OpenAIAccountModelCatalog`. The `OPENJIUWEN_OPENAI_ACCOUNT_BASE_URL` environment variable only affects the default `base_url` for those two classes when it isn't passed explicitly — it does not substitute for the required `ModelClientConfig.api_base` field.
> - Use `OpenAIAccountModelCatalog.list_model_ids()` to fetch the models currently available to the account; if the live endpoint is unreachable, it falls back to the local cache and then to the built-in model list.
> - When an agent (`ReActAgent`, and `DeepAgent` through it) runs on this provider, each model call of its agent loop carries the session's cache identity as the `session_id` header (the session id; in an agent team, each member's own id), so the backend can reuse its prompt cache from one turn to the next. An id that can't be sent as it is (non-ASCII or control characters, or more than 256 characters) is sent as a hash of it. With an API key in Responses mode (`api_mode="responses"`), the header goes only to OpenAI's own API hosts such as `api.openai.com`.

### Configure Custom Headers

When the model service is based on an OpenAI-compatible protocol and requires extra request headers, you can use `custom_headers` to inject custom headers. Examples include multi-tenant identifiers, business-side user identifiers, or gateway extension headers.

#### Config-level Headers

You can configure default headers through `custom_headers` in `ModelClientConfig`. These headers will be automatically forwarded on every request made by the current model object:

```python
from openjiuwen.core.foundation.llm import ModelClientConfig

model_client_config = ModelClientConfig(
    client_provider="OpenAI",
    api_base="https://your-openai-compatible-endpoint/v1",
    api_key="sk-****************************",
    custom_headers={
        "Token": "tenant-token",
        "UserID": "user-a",
    },
)
```

#### Request-level Headers

If a single request needs to temporarily override or supplement headers, you can pass `custom_headers` to `invoke` or `stream`:

```python
response = await model.invoke(
    messages=messages,
    custom_headers={
        "userid": "user-b",   # Overrides the config-level UserID
        "X-Trace-Id": "trace-001",
    },
)
```

#### Header Merge Rules

- Request-level `custom_headers` override config-level headers with the same name.
- Header names are compared in a case-insensitive way. For example, `UserID` and `userid` are treated as the same header.
- The framework automatically filters protected headers: `Authorization`, `Host`, `Content-Length`, `Transfer-Encoding`, and `Connection`.
- Keys or values that are `None`, empty strings, or whitespace-only strings will not be forwarded.

#### Session Header

By default, model requests carry `x-session-id`, the id of the current agent session. The main agent, each sub-agent and each team member have their own id, even when they share one model object. Without a session the header is not sent. The header goes to whichever model service you configure, including third-party services.

Use `session_header` in `ModelClientConfig` to change it or turn it off:

```python
ModelClientConfig(
    ...,
    session_header={
        "name": "x-session-id",   # Header name
        "prefix": "",             # Text put in front of the session id
        "fallback": None,         # Value sent without a session; None sends nothing
    },
)

ModelClientConfig(..., session_header=None)  # Turn it off
```

- For headers with the same name, the order of precedence is: request-level `custom_headers`, the session id, config-level `custom_headers`, `fallback`.
- A session id with non-ASCII or control characters, or longer than 256 characters, is sent as a stable hash.
- Image, speech and video generation requests do not carry this header.

#### Other Entry Points

In addition to constructing `ModelClientConfig` directly, you can also use this capability through other unified entry points:

```python
from openjiuwen.core.foundation.llm import init_model
from openjiuwen.core.single_agent.agents.react_agent import ReActAgentConfig

# Option 1: init_model
model = init_model(
    provider="OpenAI",
    model_name="qwen-plus",
    api_key="sk-****************************",
    api_base="https://your-openai-compatible-endpoint/v1",
    custom_headers={"Token": "tenant-token"},
)

# Option 2: ReActAgentConfig
react_agent_config = ReActAgentConfig()
react_agent_config.configure_custom_headers({
    "Token": "tenant-token",
    "UserID": "user-a",
})
```

### Prepare Model Input

Large models support the following main input parameters. When only `messages` is configured, the model will generate a reply directly based on context; when both `messages` and `tools` are configured, the model will combine context information with tool definitions to determine whether to call tools to fulfill user requests.

- **messages**: A list of messages arranged in conversational order. Each message object contains the sender's role (`role`) and message content (`content`). This is a **required** parameter. Input supports two common formats (`List[BaseMessage]`, `List[Dict]`):

**Method 1: Using BaseMessage type**

```python
from openjiuwen.core.foundation.llm import SystemMessage, UserMessage

messages = [
    SystemMessage(content="You are an AI assistant"),
    UserMessage(content="Hello")
]
```

**Method 2: Using dictionary type**

```python
messages = [
    {"role": "system", "content": "You are an AI assistant"},
    {"role": "user", "content": "Hello"}
]
```

- **tools**: A list of tools available to the large model. Each tool is defined using JSON Schema format, detailing required parameters, parameter types, and whether they are mandatory. This is an **optional** parameter, only used when tool calls need to be executed. Example code:

```python
# Tool definition
tools = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get current weather for a location",
        "parameters": {
            "type": "object",
            "properties": {
                "location": {
                    "type": "string",
                    "description": "City and country e.g. Paris, France"
                },
                "units": {
                    "type": "string",
                    "enum": ["metric", "imperial"],
                    "description": "Temperature unit"
                }
            },
            "required": ["location"]
        }
    }
}]
```

### Call the Model

Large model invocation supports two methods: non-streaming `invoke` and streaming `stream`, both are **async methods**:

| Method | Description | Use Cases |
|--------|-------------|-----------|
| `invoke` | Async non-streaming call, returns complete result at once | Scenarios requiring complete result at once, not sensitive to real-time requirements |
| `stream` | Async streaming call, returns response content block by block | Scenarios requiring high-concurrency real-time pushing, async non-blocking output, or displaying while generating |

#### async invoke method

Asynchronously calls the large model, obtaining complete response result at once.

**Parameters**:

- **messages** (Union[str, List[BaseMessage], List[dict]]): Input messages for calling the large model. Required.
- **tools** (Union[List[ToolInfo], List[dict], None], optional): Specify the list of tools that can be called by the model. Default value: None.
- **temperature** (float, optional): Controls randomness of model output. Value range: [0, 1]. Overrides configuration in ModelRequestConfig. Default value: None (uses configured value).
- **top_p** (float, optional): Controls diversity of model output. Value range: [0, 1]. Overrides configuration in ModelRequestConfig. Default value: None (uses configured value).
- **model** (str, optional): Specify model name. Overrides configuration in ModelRequestConfig. Default value: None (uses configured value).
- **max_tokens** (int, optional): Maximum number of tokens to generate. Default value: None.
- **stop** (str, optional): Stop sequence. Default value: None.
- **output_parser** (BaseOutputParser, optional): Output parser for parsing model response content. Default value: None.
- **timeout** (float, optional): Timeout for this request. Overrides configuration in ModelClientConfig. Default value: None (uses configured value).
- **custom_headers** (Mapping[str, Any], optional): Custom headers attached to this request. These headers are merged with `ModelClientConfig.custom_headers` in a case-insensitive manner and override config-level headers with the same name. Default value: None.

**Returns**:

**AssistantMessage**, the message object returned by the large model, containing the following main fields:
- `role`: Role, fixed as `assistant`.
- `content`: Response content text.
- `tool_calls`: Tool call list (if any).
- `usage_metadata`: Usage statistics.
- `finish_reason`: Completion reason, `stop` indicates normal end, `tool_calls` indicates tool call needed.
- `metadata`: Extra data about the reply. In Responses mode (`api_mode="responses"`), `metadata["responses_items"]` holds the model's output items (see `ResponsesModelClient` in the LLM API docs).

**Example**:

```python
import asyncio
from openjiuwen.core.foundation.llm import (
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    SystemMessage,
    UserMessage,
)


async def invoke_example():
    # Configure model client
    model_client_config = ModelClientConfig(
        client_provider="SiliconFlow",
        api_base="https://api.siliconflow.cn/v1",
        api_key="sk-****************************",
        verify_ssl=False,
    )
    model_request_config = ModelRequestConfig(
        model="Qwen/Qwen3-32B",
        temperature=0.7,
        top_p=0.95,
    )
    model = Model(
        model_client_config=model_client_config,
        model_config=model_request_config,
    )

    # Prepare model input data
    messages = [
        SystemMessage(content="You are an AI assistant"),
        UserMessage(content="Hangzhou weather")
    ]

    # Weather tool schema definition
    tools = [{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get current weather for a location",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {
                        "type": "string",
                        "description": "City and country e.g. Paris, France"
                    },
                    "units": {
                        "type": "string",
                        "enum": ["metric", "imperial"],
                        "description": "Temperature unit"
                    }
                },
                "required": ["location"]
            }
        }
    }]

    # Call the model
    response = await model.invoke(messages=messages, tools=tools)
    print(response)


if __name__ == "__main__":
    asyncio.run(invoke_example())
```

**Output result**:

```
AssistantMessage(role='assistant', content='', tool_calls=[ToolCall(id='019afe192ceee268d980f8acd98ccbc1', type='function', name='get_weather', arguments='{"location": "Hangzhou, China"}')], usage_metadata=UsageMetadata(model_name='Qwen/Qwen3-32B', input_tokens=156, output_tokens=23, total_tokens=179), finish_reason='tool_calls')
```

#### async stream method

Asynchronously streams calls to the large model, returning response content block by block.

**Parameters**:

Parameters are the same as the `invoke` method, including the optional `custom_headers`, plus `stream_events` (bool, default `False`, OpenAI Responses API mode only): with `True`, the chunks also carry typed updates, and chunks that hold only updates come too. See [ModelStreamEvent](../API%20Docs/openjiuwen.core/foundation/llm/llm.md#class-openjiuwencorefoundationllmschemastream_eventmodelstreamevent).

**Returns**:

**AsyncIterator[AssistantMessageChunk]**, async iterator, each iteration returns a response chunk, containing the following main fields:
- `content`: Content increment of current chunk.
- `reasoning_content`: Reasoning content (if model supports).
- `tool_calls`: Tool call increment (if any).
- `usage_metadata`: Usage statistics (usually only included in the last chunk).
- `finish_reason`: Completion reason.
- `metadata`: In Responses mode, the closing event's chunk carries `metadata["responses_items"]`.
- `stream_events`: With `stream_events=True`, the typed updates (`ModelStreamEvent`) the chunk carries; empty otherwise.

**Example**:

```python
import asyncio
from openjiuwen.core.foundation.llm import (
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    SystemMessage,
    UserMessage,
)


async def stream_example():
    # Configure model client
    model_client_config = ModelClientConfig(
        client_provider="SiliconFlow",
        api_base="https://api.siliconflow.cn/v1",
        api_key="sk-****************************",
        verify_ssl=False,
    )
    model_request_config = ModelRequestConfig(
        model="Qwen/Qwen3-32B",
        temperature=0.7,
        top_p=0.95,
    )
    model = Model(
        model_client_config=model_client_config,
        model_config=model_request_config,
    )

    # Prepare model input data
    messages = [ 
        SystemMessage(content="You are an AI assistant"),
        UserMessage(content="Hello")
    ]

    # Use async for to iterate over async iterator
    async for chunk in model.stream(messages=messages):
        print(chunk.content, end="", flush=True)
    print()  # Newline


if __name__ == "__main__":
    asyncio.run(stream_example())
```

**Output result**:

```
Hello
! What can I
help you with
?
```
