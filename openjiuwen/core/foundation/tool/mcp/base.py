# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import inspect
import uuid
from typing import Any, AsyncIterator, Dict, Optional

from pydantic import Field, BaseModel, model_validator

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.utils.schema_utils import SchemaUtils
from openjiuwen.core.foundation.tool.base import Tool, ToolCard, Input, Output
from openjiuwen.core.foundation.tool.schema import McpToolInfo
from openjiuwen.core.foundation.tool.auth.huawei_cloud_iam import HuaweiCloudIamAuthConfig
from openjiuwen.core.runner.callback import trigger
from openjiuwen.core.runner.callback.events import ToolCallEvents

NO_TIMEOUT = -1


class McpToolResult(BaseModel):
    """Tool result carrying failure status or multimodal data from an MCP server.

    Duck-type-compatible with the harness ``ToolOutput`` shape
    (``success`` / ``data`` / ``error``). Used by the events MCP ops layer.
    """

    success: bool = True
    data: Dict[str, Any]
    error: Optional[str] = None


def _non_text_content_summary(item: Any) -> Any:
    mime_type = getattr(item, "mimeType", None) or getattr(item, "mime_type", None)
    data = getattr(item, "data", None)
    if data is not None:
        if mime_type and str(mime_type).startswith("image/"):
            return f"[image content: {mime_type}, {len(str(data))} base64 chars]"
        return data

    if hasattr(item, "model_dump"):
        dumped = item.model_dump(exclude_none=True)
        dumped.pop("data", None)
        return dumped
    return str(item)


def extract_mcp_tool_result(tool_result: Any) -> tuple[Any, bool]:
    """Return ``(content, is_error)`` from an MCP CallToolResult.

    The MCP spec lets a server report a tool-level failure with a *successful*
    RPC by setting ``isError`` on the result. Keeping that flag next to the
    content is what lets callers distinguish "tool ran and failed" from "tool
    ran and succeeded"; before this helper the flag was dropped here, so every
    downstream layer saw a plain success string.
    """
    return extract_mcp_tool_result_content(tool_result), bool(getattr(tool_result, "isError", False))


def extract_mcp_tool_result_content(tool_result: Any) -> Any:
    """Return a compact value from an MCP CallToolResult.

    MCP servers may split one payload across multiple text blocks, append a
    metadata block after the payload, or attach non-text blocks such as images.
    Keep every text block and summarize non-text blocks in their original order
    so a text payload followed by an image is not lost.
    """
    content = getattr(tool_result, "content", None)
    if not content:
        return None

    parts: list[str] = []
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            if text:
                parts.append(text)
            continue
        summary = _non_text_content_summary(item)
        if summary is not None:
            parts.append(summary if isinstance(summary, str) else str(summary))
    if parts:
        return "\n".join(parts)
    if all(isinstance(getattr(item, "text", None), str) for item in content):
        return getattr(content[-1], "text", None)
    return None


class McpServerConfig(BaseModel):
    server_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    server_name: str
    server_path: str
    client_type: str = 'sse'
    params: Dict[str, Any] = Field(default_factory=dict)
    auth_headers: dict = Field(default_factory=dict)
    auth_query_params: Dict[str, str] = Field(default_factory=dict)
    auth: HuaweiCloudIamAuthConfig | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def validate_mcp_auth(self):
        if self.auth is not None:
            if self.client_type != "sse":
                raise build_error(StatusCode.TOOL_MCP_AUTH_CONFIG_ERROR, reason="IAM auth only supports SSE")
            import httpx

            try:
                url = httpx.URL(self.server_path)
            except httpx.InvalidURL:
                raise build_error(StatusCode.TOOL_MCP_AUTH_CONFIG_ERROR, reason="invalid IAM target URL") from None
            self.auth.ensure_target(url)
        return self


class McpToolCard(ToolCard):
    server_name: str
    server_id: str = ''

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

            result, is_error = await self._call_mcp_client(
                tool_name=self._card.name, arguments=arguments, timeout=kwargs.get("timeout", NO_TIMEOUT)
            )
            if is_error:
                # Keep the payload under ``result`` (existing consumers) and add
                # the MCP failure flag the harness / stream layer reads.
                return {"result": result, "is_error": True}
            return {"result": result}

        except Exception as e:
            raise build_error(StatusCode.TOOL_MCP_EXECUTION_ERROR, cause=e, reason=str(e), method="invoke",
                              card=self._card) from e

    async def _call_mcp_client(
        self, *, tool_name: str, arguments: Dict[str, Any], timeout: float = NO_TIMEOUT
    ) -> tuple[Any, bool]:
        """Call the client and surface a tool-level ``isError`` to the caller.

        ``call_tool_with_meta`` is optional: custom / third-party clients only
        implement the historical ``call_tool`` contract. Those keep the old
        behaviour instead of failing here.

        A subclass that overrides ``call_tool`` alone (the browser-move clients
        add reconnect / multi-content extraction there) must keep running its
        own code: an inherited ``call_tool_with_meta`` would bypass it. So the
        meta variant is only trusted when it is defined next to the effective
        ``call_tool``.
        """
        call_with_meta = getattr(self._mcp_client, "call_tool_with_meta", None)
        use_meta = callable(call_with_meta) and _meta_pairs_with_call_tool(self._mcp_client)
        call = call_with_meta if use_meta else self._mcp_client.call_tool
        call_kwargs = {}
        if timeout != NO_TIMEOUT and _accepts_timeout_keyword(call):
            call_kwargs["timeout"] = timeout
        result = await call(tool_name=tool_name, arguments=arguments, **call_kwargs)
        if use_meta:
            return result
        return result, False


def _accepts_timeout_keyword(call: Any) -> bool:
    """Preserve the historical call contract when timeout support is unknown."""
    try:
        parameters = inspect.signature(call).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        param.kind == inspect.Parameter.VAR_KEYWORD
        or (
            param.name == "timeout"
            and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        )
        for param in parameters
    )


def _meta_pairs_with_call_tool(client: Any) -> bool:
    """Whether ``call_tool_with_meta`` and ``call_tool`` come from the same class."""
    mro = type(client).__mro__
    meta_owner = next((klass for klass in mro if "call_tool_with_meta" in vars(klass)), None)
    if meta_owner is None:
        return False
    call_owner = next((klass for klass in mro if "call_tool" in vars(klass)), None)
    # Nothing to bypass when the client only speaks the meta API.
    return call_owner is None or meta_owner is call_owner
