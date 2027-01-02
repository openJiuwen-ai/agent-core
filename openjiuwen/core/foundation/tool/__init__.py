# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

from openjiuwen.core.foundation.tool.base import Input, Output, Tool, ToolBackgroundConfig, ToolCard
from openjiuwen.core.foundation.tool.attachments import (
    make_tool_attachment,
    make_tool_image,
    tool_output_with_attachments,
)
from openjiuwen.core.foundation.tool.client import (
    ClientTool,
    ClientToolContext,
    ClientToolResult,
    ClientToolStatus,
    ClientToolUnavailable,
    default_client_output,
    is_client_tool,
)
from openjiuwen.core.foundation.tool.execution import ToolExecution
from openjiuwen.core.foundation.tool.exposure import ToolExposure
from openjiuwen.core.foundation.tool.function.function import LocalFunction
from openjiuwen.core.foundation.tool.mcp.base import (
    MCPTool,
    McpToolCard, McpServerConfig, McpToolResult,
)
from openjiuwen.core.foundation.tool.mcp.client.mcp_client import McpClient
from openjiuwen.core.foundation.tool.mcp.client.playwright_client import PlaywrightClient
from openjiuwen.core.foundation.tool.mcp.client.sse_client import SseClient
from openjiuwen.core.foundation.tool.mcp.client.stdio_client import StdioClient
from openjiuwen.core.foundation.tool.mcp.client.openapi_client import OpenApiClient
from openjiuwen.core.foundation.tool.mcp.client.streamable_http_client import StreamableHttpClient
from openjiuwen.core.foundation.tool.schema import ToolInfo, ToolOutput, ToolTimeoutResult
from openjiuwen.core.foundation.tool.service_api.restful_api import RestfulApi, RestfulApiCard
from openjiuwen.core.foundation.tool.tool import tool
from openjiuwen.core.foundation.tool.form_handler.form_handler_manager import FormHandler, FormHandlerManager

__all__ = [
    # constants/alias/func
    "Input",
    "Output",
    "tool",
    # all tools
    "Tool",
    "LocalFunction",
    "ClientTool",
    "ClientToolContext",
    "ClientToolUnavailable",
    "RestfulApi",
    "MCPTool",
    # for tool info/tool call
    "ToolCard",
    "ToolBackgroundConfig",
    "ToolExposure",
    "ToolExecution",
    "ClientToolResult",
    "ClientToolStatus",
    "default_client_output",
    "is_client_tool",
    # for tools that return images
    "make_tool_attachment",
    "make_tool_image",
    "tool_output_with_attachments",
    "RestfulApiCard",
    "ToolInfo",
    "ToolOutput",
    "ToolTimeoutResult",
    # for mcp tool
    "McpToolCard",
    "McpServerConfig",
    "McpToolResult",
    # mcp client
    "McpClient",
    "SseClient",
    "StdioClient",
    "OpenApiClient",
    "PlaywrightClient",
    "StreamableHttpClient",
    # tool form handler and handler manager
    "FormHandler",
    "FormHandlerManager",
]
