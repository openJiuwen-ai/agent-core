# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import uuid
from typing import Any, AsyncIterator, Dict

from pydantic import Field, BaseModel

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.utils.schema_utils import SchemaUtils
from openjiuwen.core.foundation.tool.base import Tool, ToolCard, Input, Output
from openjiuwen.core.foundation.tool.schema import McpToolInfo
from openjiuwen.core.runner.callback import trigger
from openjiuwen.core.runner.callback.events import ToolCallEvents

NO_TIMEOUT = -1

# 工具入参里的凭据/载荷类键名（登录场景的 text/value 即密码明文，
# url 的查询串也可能携带令牌）——日志只出键名，不出值。
_SENSITIVE_ARGUMENT_KEYS = frozenset({
    "text", "value", "password", "passwd", "pwd", "token", "secret",
    "cookie", "api_key", "authorization", "url",
})


def summarize_arguments_for_log(arguments: Any) -> dict[str, Any]:
    """工具入参的日志安全摘要：键名全量保留，值一律不落盘。

    敏感键固定 ******；非敏感键也只出类型与长度（自由文本同样可能是
    用户隐私，模式脱敏拦不住自由文本）。各 transport 客户端的入参日志
    统一走这里，避免"个别 transport 脱敏、其余明文"的不一致。
    """
    if not isinstance(arguments, dict):
        return {"<non-dict>": type(arguments).__name__}
    summary: dict[str, Any] = {}
    for key, value in arguments.items():
        key_text = str(key)
        if key_text.lower() in _SENSITIVE_ARGUMENT_KEYS:
            summary[key_text] = "******"
        elif isinstance(value, str):
            summary[key_text] = f"<str len={len(value)}>"
        else:
            summary[key_text] = f"<{type(value).__name__}>"
    return summary


def extract_mcp_tool_result_content(tool_result: Any) -> Any:
    """Return a compact value from an MCP CallToolResult."""
    content = getattr(tool_result, "content", None)
    if not content:
        return None

    item = content[-1]
    text = getattr(item, "text", None)
    if text is not None:
        return text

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


class McpServerConfig(BaseModel):
    server_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    server_name: str
    server_path: str
    client_type: str = 'sse'
    params: Dict[str, Any] = Field(default_factory=dict)
    auth_headers: dict = Field(default_factory=dict)
    auth_query_params: Dict[str, str] = Field(default_factory=dict)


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

            result = await self._mcp_client.call_tool(tool_name=self._card.name, arguments=arguments)
            return {"result": result}

        except Exception as e:
            raise build_error(StatusCode.TOOL_MCP_EXECUTION_ERROR, cause=e, reason=str(e), method="invoke",
                              card=self._card)
