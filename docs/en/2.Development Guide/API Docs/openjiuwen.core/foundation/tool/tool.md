# openjiuwen.core.foundation.tool

The `openjiuwen.core.foundation.tool` module provides abstract definitions and multiple implementations of tools (Tool), supporting local functions, RESTful APIs, and MCP (Model Context Protocol) tools. Tools are the bridge for Agents to interact with the external world.

## alias Input

```python
Input = TypeVar('Input', contravariant=True)
```

Generic type variable for tool input.

## alias Output

```python
Output = TypeVar('Output', contravariant=True)
```

Generic type variable for tool output.

## class ToolCard

```python
class ToolCard(BaseCard)
```

Tool card data class, inheriting from `BaseCard`, containing basic information and parameter definitions of the tool.

* **id** (str, optional): Unique identifier of the tool.
* **name** (str, optional): Tool name. Must match `[a-zA-Z0-9_-]` because it is forwarded to the model gateway as the function name; put any human-readable (e.g. non-ASCII) wording in `description` instead.
* **description** (str, optional): Tool description.
* **input_params** (Dict[str, Any] | Type[BaseModel], optional): Input parameter schema of the tool. Can be a JSON Schema dictionary or Pydantic model class. Defaults to empty dictionary, indicating no input parameter schema, accepting any input.
* **background** (ToolBackgroundConfig, optional) controls background execution. Before registering the tool, set `tool.card.background.background_hint_after_ms` to adjust when the host suggests moving a foreground command to the background. The default is 30,000 milliseconds from command start. Set it to `None` or a non-positive value to hide the hint. This leaves manual handoff and `auto_background_after_ms` unchanged.

### tool_info
```python
def tool_info() -> ToolInfo
```

Convert the tool card to a `ToolInfo` object for LLM invocation.

**Returns**:

**ToolInfo**, tool information recognizable by LLM.

## class Tool

```python
class Tool(card: ToolCard)
```

Abstract base class for tools.

Defines the basic behavior of tools, and all specific tool implementations should inherit from this class.

**Parameters**:

* **card** (ToolCard): Tool card that defines the behavior and parameters of the tool. Cannot be None, and must contain id.

### card
```python
@property
def card() -> ToolCard
```

Get the card corresponding to the tool.

**Returns**:

**ToolCard**, the configuration card of the tool.

### invoke

```python
async def invoke(inputs: Input, **kwargs) -> Output
```
Execute the tool and return the complete result.

This is an abstract method, and subclasses must implement the specific execution logic.

**Parameters**:

* **inputs** (Input): Structured input data conforming to the tool's input schema.
* **\*\*kwargs**: Additional execution parameters, such as timeout, retry strategy, or tool-specific options.

**Returns**:

**Output**, the complete result of tool execution.

### stream

```python
async def stream(inputs: Input, **kwargs) -> AsyncIterator[Output]
```

Execute the tool and return results in a streaming manner.

This is an abstract method that supports partial result returns for long-running operations.

**Parameters**:

* **inputs** (Input): Structured input data conforming to the tool's input schema.
* **\*\*kwargs**: Additional streaming execution parameters.

**Returns**:

**AsyncIterator[Output]**, an iterator of incremental results during tool execution.

### render_for_llm

```python
def render_for_llm(output: Any) -> str
```

Render an `invoke` result into the plain text the model reads. The agent calls it once per tool call when building the tool-result message (`ToolMessage`); the structured result itself stays intact for program consumers such as rails, events and logs. Override it in a subclass to customize the text the model sees.

Default behavior:

* A `ToolOutput` with `success=True` renders `data["content"]`; a string `data` is used as-is, and any other payload without `content` is serialized as JSON.
* A `ToolOutput` with `success=False` renders `error`, falling back to the payload when `error` is empty.
* An empty rendering becomes a short placeholder, so the model never receives a blank tool result.
* A result that is not a `ToolOutput` (e.g. from a plain function or a REST API) renders as `str(output)`.

If a custom implementation raises, the agent logs it and falls back to the default rendering instead of turning a finished tool call into an execution failure.

**Parameters**:

* **output** (Any): The value returned by `invoke`, normally a `ToolOutput`.

**Returns**:

**str**, the model-facing text of the tool result.

## Images in tool results

A tool hands pictures to the model in `data["multimodal"]` of its `ToolOutput`. The agent shows each picture to the model with the call that made it. In Responses mode the picture is fitted to the provider's limits before it is sent (see `ResponsesModelClient` in the LLM API docs).

### make_tool_image

```python
def make_tool_image(image: bytes | str, *, mime_type: str | None = None, source: str = "tool", source_path: str = "", keep_in_context: bool = True) -> dict
```

Build one image item for a tool result.

**Parameters**:

* **image** (bytes | str): The picture as raw bytes, base64 text, or a `data:image/...;base64,` URL. Whitespace in text, such as line breaks, is removed. An http(s) URL is refused: the tool downloads the picture itself.
* **mime_type** (str, optional): The picture's type, such as `"image/png"`. Without it, bytes and base64 text are recognised by their first bytes (PNG, JPEG, GIF, WebP, BMP).
* **source** (str): Who made the picture. The model reads `Image loaded from {source}: {source_path}`. Default value: `"tool"`.
* **source_path** (str): What the picture is, such as a file path. Default value: `""`.
* **keep_in_context** (bool): `False` shows the picture once: after the model has answered, later requests carry a short note in its place. Default value: `True`.

**Returns**:

**dict**, the item, with `type`, `source`, `source_path`, `mime_type`, `data_url` and, when `False`, `keep_in_context`.

**Exceptions**:

* **BaseError**: `TOOL_ATTACHMENT_INVALID` when the picture or its type can't be used.

### tool_output_with_attachments

```python
def tool_output_with_attachments(content: str, attachments: Iterable[dict], *, success: bool = True, error: str | None = None, **data) -> ToolOutput
```

Build a tool result that carries attachments for the model.

**Parameters**:

* **content** (str): The text the model reads as the tool's result.
* **attachments** (Iterable[dict]): Items from `make_tool_image` or `make_tool_attachment`.
* **success** (bool): Whether the call succeeded. Default value: `True`.
* **error** (str, optional): The error text of a failed call. Default value: `None`.
* **\*\*data**: More fields for `data`, for rails and hosts; the model doesn't read them.

**Returns**:

**ToolOutput**, whose `data` holds `content`, the extra fields and, when there are attachments, the `multimodal` list.

**Exceptions**:

* **BaseError**: `TOOL_ATTACHMENT_INVALID` when an attachment isn't an item from `make_tool_image` or `make_tool_attachment`, or when `data` has a `multimodal` field.

**Example**:

```python
from openjiuwen.core.foundation.tool import make_tool_image, tool_output_with_attachments

async def invoke(self, inputs, **kwargs):
    png = render_chart(inputs)  # bytes
    image = make_tool_image(png, source="chart", source_path="sales.png")
    return tool_output_with_attachments("Chart drawn.", [image])
```

## Files, audio and video in tool results

A tool hands PDFs and other files, audio and video to the model the same way, with items from `make_tool_attachment`. A file or video goes in the tool result where the provider takes it there; audio, and video elsewhere, goes in a user message right after the tool results, and the tool result says so (see `ResponsesModelClient` in the LLM API docs). Otherwise, and in Chat mode, the model reads the file's text (a PDF, a text or code file, or a Word or Excel file) or a short note. Files that can't be read, and files, audio or video with no bytes, always go as a note. `ReActAgent` keeps an attachment's data only where its provider sends it, so after a switch to a model that takes it, earlier ones go as their text or a note.

### make_tool_attachment

```python
def make_tool_attachment(data: bytes | str, *, mime_type: str | None = None, filename: str | None = None, source: str = "tool", source_path: str = "", text: str | None = None) -> dict
```

Build one attachment item for a tool result: an image, a file (such as a PDF), audio or video.

**Parameters**:

* **data** (bytes | str): The content as raw bytes, base64 text, or a `data:...;base64,` URL. Whitespace in text is removed. An http(s) URL is refused: the tool downloads the content itself.
* **mime_type** (str, optional): The content's type, such as `"application/pdf"`. Without it, a data URL keeps its own type, and bytes and base64 text are recognised by their first bytes (images, PDF, WAV, MP3 with an ID3 tag, OGG, FLAC, MP4, 3GP, WebM); pass it for anything else, such as Word or text files, and for MKV, MOV or AVI video. Raw PCM audio goes as a note: send WAV.
* **filename** (str, optional): The file name the provider is given. Default value: the last part of `source_path`, given the type's extension if it has none.
* **source** (str): Who made the attachment. Default value: `"tool"`.
* **source_path** (str): What the attachment is, such as a file path. Default value: `""`.
* **text** (str, optional): What the model reads where the file can't go natively. By default, the text of a PDF, a text or code file, or a Word or Excel file; other files get a note. Ignored when there are no bytes. Default value: `None`.

**Returns**:

**dict**, the item, with `type` (`"file"`, `"audio"` or `"video"`), `source`, `source_path`, `mime_type`, `filename`, `data_url` and, when it has any, `text`; a file that can't be read has `unreadable` set to `True` instead. An image gives `make_tool_image`'s item.

**Exceptions**:

* **BaseError**: `TOOL_ATTACHMENT_INVALID` when the content or its type can't be used.

**Example**:

```python
from openjiuwen.core.foundation.tool import make_tool_attachment, tool_output_with_attachments

async def invoke(self, inputs, **kwargs):
    pdf = export_report(inputs)  # bytes
    report = make_tool_attachment(pdf, source="reports", source_path="q3.pdf")
    return tool_output_with_attachments("Report exported.", [report])
```

## Auth

Tools are registered with SSL authentication and parameter authentication by default, and support custom registration of authentication methods. For details, please refer to [auth.md](./auth/auth.md).

## class LocalFunction

```python
class LocalFunction(card: ToolCard, func: Callable, *, render: Callable[[Any], str] | None = None)
```

Local function tool class.

**Parameters**:

* **card** (ToolCard): Tool card.
* **func** (Callable): Local callable object to be wrapped. Cannot be None.
* **render** (Callable[[Any], str] | None, optional): Result renderer used instead of the default `render_for_llm` to produce the model-facing text, so function-backed tools can customize rendering without a subclass. Default: `None`.

### invoke
```python
async def invoke(inputs: Input, **kwargs) -> Output
```

Execute a local function.


**Parameters**:

* **inputs** (Input): Input data.
* **\*\*kwargs**: Optional parameters, supporting the following optional parameters:
  * **skip_inputs_validate** (bool): Whether to validate input `inputs` based on `ToolCard`'s `input_params`. Default is `True`.

**Returns**:

**Output**, the return value of the function.

### stream
```python
async def stream(inputs: Input, **kwargs) -> AsyncIterator[Output]
```

Execute a local function in a streaming manner.

Only supports generator functions (Generator) or async generator functions (AsyncGenerator).

**Parameters**:

* **inputs** (Input): Input data.
* **\*\*kwargs**: Optional parameters, supporting the following optional parameters:
  * **skip_inputs_validate** (bool): Whether to validate input `inputs` based on `ToolCard`'s `input_params`. Default is `True`.

**Returns**:

**AsyncIterator[Output]**, an async iterator of values yielded by the function.

## decrator @tool

```python
def tool(
    func: Optional[Callable] = None,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    input_params: Optional[Union[Dict[str, Any], Type[BaseModel]]] = None,
    card: Optional[ToolCard] = None,
    auto_extract: bool = True
) -> LocalFunction | Callable[[Callable], LocalFunction]
```

Universal decorator for converting functions to `LocalFunction` tools.

Supports multiple usage patterns: as a parameterless decorator, parameterized decorator, or direct function call.

**Parameters**:

* **func** (Callable, optional): Function to be decorated. If used as a decorator, this parameter is automatically passed by Python.
* **name** (str, optional): Override the function name. If not provided, the function name is used by default.
* **description** (str, optional): Override the function description. If not provided, attempts to obtain from docstring or auto-extraction.
* **input_params** (Dict[str, Any] | Type[BaseModel], optional): Custom parameter schema.
* **card** (ToolCard, optional): Pre-built `ToolCard`.
* **auto_extract** (bool, optional): Whether to automatically extract parameter schema from function signature. Default is True.

**Returns**:

**LocalFunction | Callable[[Callable], LocalFunction]**, returns a `LocalFunction` instance (if direct call or parameterless decorator) or decorator function.

**Example**:

```python
>>> import asyncio
>>> from openjiuwen.core.foundation.tool import tool
>>> 
>>> # 1. Basic usage
>>> @tool
>>> def add(a: int, b: int) -> int:
>>>     """Add two numbers"""
>>>     return a + b
>>> 
>>> # 2. Custom metadata
>>> @tool(name="multiply", description="Multiply two numbers")
>>> def mul(x: int, y: int) -> int:
>>>     return x * y
>>> 
>>> # 3. Async streaming tool
>>> @tool
>>> async def count_up(n: int):
>>>     for i in range(n):
>>>         yield i
>>> 
>>> async def main():
>>>     print(await add.invoke({"a": 1, "b": 2}))
>>>     print(await mul.invoke({"x": 3, "y": 4}))
>>>     async for i in count_up.stream({"n": 3}):
>>>         print(i, end=" ")
>>> 
>>> # Run example (please run in async environment for actual use)
>>> # asyncio.run(main())
```

## class RestfulApiCard

```python
class RestfulApiCard(ToolCard)
```

RESTful API tool card data class, inheriting from `ToolCard`.

* **url** (str): API path, e.g., `/api/v1/users`. Must be a valid URL.
* **method** (Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]): HTTP method. Supports all standard HTTP methods. Default is "POST".
* **headers** (Dict[str, Any], optional): Request headers.
* **queries** (Dict[str, Any], optional): Request query parameters.
* **paths** (Dict[str, Any], optional): URL path parameters.
* **timeout** (float, optional): Request timeout in seconds. Default is 60.0.
* **max_response_byte_size** (int, optional): Maximum response byte size. Default is 10MB.
* **name** (str, optional): Tool name.
* **description** (str, optional): Tool description.
* **input_params** (Dict[str, Any] | Type[BaseModel], optional): Input parameter schema.

## class RestfulApi

```python
class RestfulApi(card: RestfulApiCard)
```

RESTful API tool implementation. Calls remote APIs through HTTP requests. Does not support the `stream` method.

**Parameters**:

* **card** (RestfulApiCard): API configuration card.

### invoke
```python
async def invoke(inputs: Input, **kwargs) -> Output
```

Send HTTP request and return response result.

**Parameters**:

* **inputs** (Input): Input parameters, which will be mapped to Body, Query, Path, Header, or Form according to configuration.
* **\*\*kwargs**: Optional parameters, supporting the following optional parameters:
  * **skip_inputs_validate** (bool): Whether to validate input `inputs` based on `ToolCard`'s `input_params`. Default is `True`.
  * **max_response_byte_size** (int): Maximum byte length of HTTP response, default is `RestfulApiCard`'s `max_response_byte_size` value.
  * **timeout** (float): HTTP request timeout in seconds, default is `RestfulApiCard`'s `timeout` value.

**Returns**:

**Output**, JSON data of API response.

**Example**:

```python
>>> from openjiuwen.core.foundation.tool import RestfulApi, RestfulApiCard
>>> 
>>> card = RestfulApiCard(
>>>     name="get_user",
>>>     description="Get user info",
>>>     url="https://api.example.com/users/{user_id}",
>>>     method="GET",
>>>     paths={"user_id": 123}, # Default path parameters
>>>     input_params={"type": "object", "properties": {"user_id": {"type": "integer"}}}
>>> )
>>> 
>>> api_tool = RestfulApi(card)
>>> # await api_tool.invoke({"user_id": 456})
```

## class McpToolCard

```python
class McpToolCard(ToolCard)
```

MCP tool card data class, inheriting from `ToolCard`.


* **server_name** (str): MCP server name.
* **server_id** (str, optional): Server ID, default is empty string.
* **name** (str, optional): Tool name.
* **description** (str, optional): Tool description.
* **input_params** (Dict[str, Any] | Type[BaseModel], optional): Input parameter schema.

## class MCPTool

```python
class MCPTool(mcp_client: Any, tool_info: McpToolCard)
```

MCP (Model Context Protocol) tool implementation. Wraps MCP client to call remote MCP tools. Does not support the `stream` method.

**Parameters**:

* **mcp_client** (Any): MCP client instance (e.g., `McpClient` subclass).
* **tool_info** (McpToolCard): MCP tool configuration card.

### invoke
```python
async def invoke(inputs: Input, **kwargs) -> Output
```
Call MCP tool.

**Parameters**:

* **inputs** (Input): Input parameters, which will be mapped to Body, Query, Path, or Header according to configuration.
* **\*\*kwargs**: Optional parameters.

**Returns**:

**Output**, dictionary containing results `{"result": ...}`.

**Example**:

```python
>>> from openjiuwen.core.foundation.tool import MCPTool, McpToolCard
>>> from unittest.mock import AsyncMock
>>> 
>>> # Mock MCP Client
>>> mock_client = AsyncMock()
>>> mock_client.call_tool.return_value = "Result"
>>> 
>>> card = McpToolCard(
>>>     name="mcp_tool",
>>>     server_name="test_server"
>>> )
>>> 
>>> mcp_tool = MCPTool(mcp_client=mock_client, tool_info=card)
>>> # await mcp_tool.invoke({})
```
