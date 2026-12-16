# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""How the browser MCP clients turn an MCP call result into a tool result.

The browser clients replace the core stdio and streamable-HTTP clients for
every MCP server in the process (``_ensure_openjiuwen_client_patch``), so they
convert results with the core ``extract_mcp_tool_result_content``, plus two
browser rules:

- Images are kept only when the server asks for them
  (``McpServerConfig.include_image_content``) and the current run allows
  image input (``image_input_allowed``). The browser service runs its worker
  agent with the browser model's answer, so a model without image support gets
  the core text placeholder instead of the screenshot.
- Audio and other non-image binary blocks become ``[binary content: <mime>]``,
  and resource links become their URI, as the browser clients always wrote
  them, so their base64 never reaches the model as text.
"""

from contextvars import ContextVar
from typing import Any, Optional

from mcp.types import TextContent

from openjiuwen.core.foundation.tool.mcp.base import extract_mcp_tool_result_content

# None: no run decided, the server config alone decides. False: no images.
image_input_allowed: ContextVar[Optional[bool]] = ContextVar("browser_mcp_image_input_allowed", default=None)


def _keep_payloads_short(tool_result: Any) -> Any:
    content = getattr(tool_result, "content", None)
    if not content:
        return tool_result
    blocks = []
    for item in content:
        if getattr(item, "text", None) is None:
            uri = getattr(item, "uri", None)
            mime = getattr(item, "mimeType", None) or getattr(item, "mime_type", None)
            if uri:
                item = TextContent(type="text", text=str(uri))
            elif getattr(item, "data", None) is not None and not str(mime or "").startswith("image/"):
                item = TextContent(type="text", text=f"[binary content: {mime or 'application/octet-stream'}]")
        blocks.append(item)
    if all(new is old for new, old in zip(blocks, content)):
        return tool_result
    return tool_result.model_copy(update={"content": blocks})


def extract_browser_mcp_tool_result(tool_result: Any, *, include_image_content: bool, tool_name: str) -> Any:
    """Convert an MCP call result like the core clients do, with the browser rules above."""
    return extract_mcp_tool_result_content(
        _keep_payloads_short(tool_result),
        include_image_content=include_image_content and image_input_allowed.get() is not False,
        tool_name=tool_name,
    )
