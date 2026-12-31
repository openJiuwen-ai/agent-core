# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional, Union

from pydantic import Field, BaseModel

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error
from openjiuwen.core.common.utils.schema_utils import SchemaUtils
from openjiuwen.core.foundation.tool.attachments import make_tool_attachment, make_tool_image
from openjiuwen.core.foundation.tool.base import (
    EMPTY_SUCCESS_TEXT,
    Input,
    Output,
    Tool,
    ToolCard,
    render_payload_text,
    render_tool_output,
)
from openjiuwen.core.foundation.tool.schema import McpToolInfo
from openjiuwen.core.runner.callback import trigger
from openjiuwen.core.runner.callback.events import ToolCallEvents

NO_TIMEOUT = -1


def mcp_model_tool_prefix(server_name: str) -> str:
    """Prefix AbilityManager puts on a server's model-facing tool names."""
    return f"mcp_{server_name}_"


def mcp_model_tool_name(server_name: str, tool_name: str) -> str:
    """Model-facing name AbilityManager registers for an MCP tool."""
    return f"{mcp_model_tool_prefix(server_name)}{tool_name}"


def preserve_mcp_tool_result_status(tool_result: Any, content: Any) -> Any:
    """Carry explicit MCP failures through extraction without changing successful values."""
    if getattr(tool_result, "isError", False) is not True:
        return content

    error_parts = []
    for item in (getattr(tool_result, "content", None) or []):
        text = getattr(item, "text", None)
        if isinstance(text, str) and text:
            error_parts.append(text)
    error = "\n\n".join(error_parts)
    if not error.strip():
        error = "MCP tool reported an error."

    # MCPTool.invoke passes this type through instead of hiding the status in {"result": ...}.
    if isinstance(content, McpToolResult):
        return content.model_copy(update={"success": False, "error": error})
    return McpToolResult(success=False, data={"result": content}, error=error)


def extract_mcp_tool_result_content(
    tool_result: Any,
    *,
    include_image_content: bool = False,
    tool_name: str = "",
) -> Any:
    """Return a compact value from an MCP CallToolResult.

    All content blocks are preserved: text blocks (and image placeholders)
    are joined in order, so multi-block results (e.g. action confirmation
    text plus a screenshot) no longer lose everything but the last block.

    Image blocks become text placeholders by default. Servers whose images
    the model must see opt in via ``McpServerConfig.include_image_content``;
    the result is then an ``McpToolResult`` whose ``data`` holds the text
    plus data-URL image items, which the multimodal tool-result pipeline
    delivers to the model.

    Audio blocks and binary embedded resources (PDFs, ...) always become
    attachment items in ``multimodal``, never base64 in the text: the agent
    shows the model a file's text or a note where it can't take them.

    Explicit MCP errors return ``McpToolResult(success=False)`` with the
    converted content and server error text preserved.
    """
    content = getattr(tool_result, "content", None)
    if not content:
        return preserve_mcp_tool_result_status(tool_result, None)

    text_parts = []
    images = []
    attachments = []
    for item in content:
        text = getattr(item, "text", None)
        if text is not None:
            text_parts.append(text)
            continue

        mime_type = getattr(item, "mimeType", None) or getattr(item, "mime_type", None)
        data = getattr(item, "data", None)
        resource = getattr(item, "resource", None)
        if data is None and getattr(resource, "blob", None) is not None:
            # An embedded binary resource: an attachment, like audio, not base64 in the text.
            mime_type = getattr(resource, "mimeType", None) or mime_type
            data = resource.blob
        if data is not None:
            mime_type = str(mime_type).lower() if mime_type else None  # types are case-insensitive
            if mime_type and mime_type.startswith("image/"):
                if include_image_content:
                    images.append((str(mime_type), data))
                else:
                    text_parts.append(f"[image content: {mime_type}, {len(str(data))} base64 chars]")
                continue
            if mime_type or resource is not None:
                source_path = str(getattr(resource, "uri", "") or "") or tool_name or "mcp_tool"
                attachment = _mcp_attachment(data, mime_type, source_path)
                if isinstance(attachment, str):
                    text_parts.append(attachment)
                elif attachment["type"] == "image" and not include_image_content:
                    # Bytes without a type that turn out to be an image stay out like any other image.
                    text_parts.append(f"[image content: {attachment['mime_type']}, {len(str(data))} base64 chars]")
                else:
                    attachments.append(attachment)
                continue
            if len(content) == 1:
                return preserve_mcp_tool_result_status(tool_result, data)
            text_parts.append(str(data))
            continue

        if hasattr(item, "model_dump"):
            dumped = item.model_dump(exclude_none=True)
            dumped.pop("data", None)
            if len(content) == 1:
                return preserve_mcp_tool_result_status(tool_result, dumped)
            text_parts.append(str(dumped))
            continue
        if len(content) == 1:
            return preserve_mcp_tool_result_status(tool_result, str(item))
        text_parts.append(str(item))

    text = "\n\n".join(text_parts)

    if images or attachments:
        image_count = len(images) + sum(item["type"] == "image" for item in attachments)
        if image_count:
            note = f"{image_count} image(s) attached as multimodal input."
            text = f"{text}\n\n{note}" if text else note
        result = McpToolResult(
            data={
                # The agent adds each attachment's text or note (see message_attachments).
                "content": text,
                "multimodal": [
                    make_tool_image(data, mime_type=mime_type, source="mcp", source_path=tool_name or "mcp_tool")
                    for mime_type, data in images
                ] + attachments,
            }
        )
        return preserve_mcp_tool_result_status(tool_result, result)
    return preserve_mcp_tool_result_status(tool_result, text)


def _mcp_attachment(data: Any, mime_type: Optional[str], source_path: str) -> Union[dict[str, Any], str]:
    """An attachment item for MCP audio or a binary resource; a short note when the data can't be used."""
    try:
        return make_tool_attachment(str(data), mime_type=mime_type or None, source="mcp", source_path=source_path)
    except BaseError as error:
        return f"[{mime_type or 'binary'} content not shown: {error.message}]"


class McpServerConfig(BaseModel):
    server_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    server_name: str
    server_path: str
    client_type: str = 'sse'
    params: Dict[str, Any] = Field(default_factory=dict)
    auth_headers: dict = Field(default_factory=dict)
    auth_query_params: Dict[str, str] = Field(default_factory=dict)
    include_image_content: bool = Field(
        default=False,
        description=(
            "Bridge image content blocks into multimodal tool-result data instead of a text placeholder. "
            "Opt-in for servers whose images the model must see (e.g. cua-driver screenshots)."
        ),
    )
    skill_gated: bool = Field(
        default=False,
        description=(
            "Whether this server's tools are skill-gated: hidden from the "
            "searchable deferred catalog (tool_search cannot find them) and "
            "unlocked only through a skill's metadata.include_tools "
            "pre-activation. Declared here — the registration owns the "
            "hiding right, SKILL.md only names what to pre-activate."
        ),
    )
    allowed_tools: Optional[List[str]] = Field(
        default=None,
        description=(
            "Underlying MCP tool names (before the mcp_<server_name>_ model-facing prefix) "
            "that may be exposed to the model and invoked. None (default) exposes every tool "
            "the server lists; an empty list exposes none. Names not present on the server "
            "are ignored."
        ),
    )

    @property
    def server_tls_verify(self) -> bool:
        """Whether HTTPS connections for this MCP transport verify the peer certificate."""
        return self.params.get("server_tls_verify") is not False


class McpToolResult(BaseModel):
    """Tool result carrying failure status or multimodal data from an MCP server.

    Duck-type-compatible with the harness ``ToolOutput`` shape
    (``success`` / ``data`` / ``error``) so the react-agent multimodal
    pipeline consumes it without core importing harness. It deliberately
    stays a separate model: its serialized form is streamed to upper layers
    as the structured tool result and must not grow ``ToolOutput`` fields.
    """

    success: bool = True
    data: Dict[str, Any]
    error: Optional[str] = None


def mcp_tool_annotations(tool: Any) -> Optional[Dict[str, Any]]:
    """The hints an MCP server gives about a listed tool, as a dict; ``None`` when it gives none.

    ``tool`` is an MCP SDK ``Tool``; its ``annotations`` are ``ToolAnnotations``
    (``title``, ``readOnlyHint``, ``destructiveHint``, ``idempotentHint``,
    ``openWorldHint``) or a plain dict.
    """
    annotations = getattr(tool, "annotations", None)
    if annotations is None:
        return None
    if isinstance(annotations, dict):
        return dict(annotations)
    dump = getattr(annotations, "model_dump", None)
    return dump(exclude_none=True) if callable(dump) else None


class McpToolCard(ToolCard):
    server_name: str
    server_id: str = ''
    annotations: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "Hints the MCP server gives about the tool (MCP ToolAnnotations, such as readOnlyHint and "
            "destructiveHint). The server describes itself and may be wrong; treat them as defaults only."
        ),
    )

    def tool_info(self):
        return McpToolInfo(name=self.name, description=self.description, parameters=self.input_params,
                           server_name=self.server_name)


class MCPTool(Tool):
    """MCP Tool class that wraps MCP server tools for LLM modules"""

    def __init__(self, mcp_client: Any, tool_info: McpToolCard):  # McpClient or its subclasses
        """
        Initialize MCP Tool

        Args:
            mcp_client: Instance of McpToolClient or its subclasses
            tool_name: Name of the MCP tool
            server_name: Name of the MCP server (for logging and identification)
        """
        super().__init__(tool_info)
        if mcp_client is None:
            raise build_error(StatusCode.TOOL_MCP_CLIENT_NOT_SUPPORTED, card=self._card)
        self._mcp_client = mcp_client

    async def stream(self, inputs: Input, **kwargs) -> AsyncIterator[Output]:
        raise build_error(StatusCode.TOOL_STREAM_NOT_SUPPORTED, card=self._card)

    async def invoke(self, inputs: Input, **kwargs) -> Output:
        try:
            # Prepare arguments for MCP tool call
            arguments = inputs if isinstance(inputs, dict) else {}
            if self._card.input_params is not None:
                await trigger(
                    ToolCallEvents.TOOL_PARSE_STARTED,
                    tool_name=self.card.name, tool_id=self.card.id,
                    raw_inputs=inputs, schema=self._card.input_params)
                skip_none_value = kwargs.get("skip_none_value", True)
                arguments = SchemaUtils.format_with_schema(inputs, self._card.input_params,
                                                           skip_none_value=False,
                                                           skip_validate=kwargs.get("skip_inputs_validate", False))
                if skip_none_value:
                    arguments = SchemaUtils.remove_none_values(arguments) or {}
                await trigger(
                    ToolCallEvents.TOOL_PARSE_FINISHED,
                    tool_name=self.card.name, tool_id=self.card.id,
                    formatted_inputs=arguments)

            timeout = kwargs.get("timeout")
            if timeout is None:
                result = await self._mcp_client.call_tool(tool_name=self._card.name, arguments=arguments)
            else:
                result = await self._mcp_client.call_tool(
                    tool_name=self._card.name,
                    arguments=arguments,
                    timeout=timeout,
                )
            if isinstance(result, McpToolResult):
                return result
            return {"result": result}

        except Exception as e:
            raise build_error(StatusCode.TOOL_MCP_EXECUTION_ERROR, cause=e, reason=str(e), method="invoke",
                              card=self._card)

    def render_for_llm(self, output: Any) -> str:
        """Render an MCP call result as its extracted content.

        ``invoke`` wraps a plain result as ``{"result": value}``; the model reads
        the value itself (text as-is, structured values as JSON) instead of the
        wrapper. A multimodal ``McpToolResult`` renders its ``content`` text.
        """
        if isinstance(output, McpToolResult):
            return render_tool_output(output)
        text = render_payload_text(output["result"])
        return text if text.strip() else EMPTY_SUCCESS_TEXT
