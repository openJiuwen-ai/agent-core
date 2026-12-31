# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import asyncio
from contextlib import AsyncExitStack
from typing import Any, List, Optional

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool import McpToolCard
from openjiuwen.core.foundation.tool.mcp.base import (
    NO_TIMEOUT,
    McpServerConfig,
    extract_mcp_tool_result_content,
    mcp_tool_annotations,
)
from openjiuwen.core.foundation.tool.mcp.client.mcp_client import McpClient


class PlaywrightClient(McpClient):
    """Playwright browser session based MCP client"""
    __client_name__ = "playwright"

    def __init__(self, config: McpServerConfig):
        super().__init__(config)
        self._name = config.server_name
        self._client = None
        self._session = None
        self._read = None
        self._write = None
        self._params = config.params if config.params else {}
        self._exit_stack = AsyncExitStack()
        self._is_disconnected: bool = False

    async def connect(self, *, timeout: float = NO_TIMEOUT) -> bool:
        """Establish connection to Playwright MCP server"""
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.sse import sse_client
        from mcp.client.stdio import stdio_client

        try:
            # Determine client type based on server_path type
            if isinstance(self._server_path, StdioServerParameters):
                self._client = stdio_client(self._server_path)
                self._read, self._write = await self._exit_stack.enter_async_context(self._client)
                logger.debug("Using Stdio transport for Playwright client")
            elif isinstance(self._server_path, str) and self._server_path.startswith(("http://", "https://")):
                self._client = sse_client(self._server_path)
                self._read, self._write = await self._exit_stack.enter_async_context(self._client)
                logger.debug("Using SSE transport for Playwright client")
            else:
                raise ValueError(f"Unsupported server_path type: {type(self._server_path)}")
            self._session = await self._exit_stack.enter_async_context(
                ClientSession(self._read, self._write, sampling_callback=None))
            await self._session.initialize()
            self._is_disconnected = False
            logger.info("Playwright client connected successfully")
            return True
        except Exception as e:
            logger.error(f"Playwright connection failed: {e}")
            await self.disconnect()
            return False

    async def disconnect(self, *, timeout: float = NO_TIMEOUT) -> bool:
        """Close SSE connection"""
        if self._is_disconnected:
            logger.info("Playwright client disconnected successfully")
            return True
        try:
            await self._exit_stack.aclose()
            logger.info("Playwright client disconnected successfully")
            self._is_disconnected = True
            return True
        except (asyncio.CancelledError, RuntimeError):
            if self._client:
                await self._client.__aexit__(None, None, None)
            logger.info("Playwright client disconnected successfully")
            self._is_disconnected = True
            return True
        except Exception as e:
            logger.error(f"Playwright disconnection failed: {e}")
            return False
        finally:
            self._session = None
            self._client = None
            self._read = None
            self._write = None

    def _resolve_timeout(self, timeout: float) -> float:
        """Resolve an operation bound: explicit > config timeout_s > 60s.

        Used by list_tools, where a dead server must fail fast instead of
        hanging the caller.
        """
        if isinstance(timeout, (int, float)) and timeout > 0:
            return float(timeout)
        configured = self._params.get("timeout_s")
        if isinstance(configured, (int, float)) and configured > 0:
            return float(configured)
        return 60.0

    def _resolve_call_bound(self, timeout: float) -> Optional[float]:
        """Resolve the per-call bound for ``call_tool``: explicit > config, else unbounded.

        A browser tool call may legitimately run minutes (long navigations,
        scrapes), so ``NO_TIMEOUT`` without a configured ``timeout_s`` keeps
        the SDK default of no per-call ceiling — matching
        ``StreamableHttpClient`` and the pre-fix behavior (issue #1976
        review). Pass an explicit ``timeout`` or set
        ``params["timeout_s"]`` to bound the call.
        """
        if isinstance(timeout, (int, float)) and timeout > 0:
            return float(timeout)
        configured = self._params.get("timeout_s")
        if isinstance(configured, (int, float)) and configured > 0:
            return float(configured)
        return None

    async def list_tools(self, *, timeout: float = NO_TIMEOUT) -> List[Any]:
        """List available browser tools"""
        if not self._session:
            raise RuntimeError("Not connected to Playwright server")

        try:
            async with asyncio.timeout(self._resolve_call_bound(timeout)):
                tools = await self._list_all_tools(self._session)
            tools_list = [
                McpToolCard(
                    name=tool.name,
                    server_name=self._name,
                    description=getattr(tool, "description", ""),
                    input_params=getattr(tool, "inputSchema", {}),
                    annotations=mcp_tool_annotations(tool),
                )
                for tool in tools
            ]
            logger.info(f"Retrieved {len(tools_list)} browser tools from Playwright server")
            return tools_list
        except Exception as e:
            logger.error(f"Failed to list browser tools: {e}")
            raise

    async def call_tool(self, tool_name: str, arguments: dict, *, timeout: float = NO_TIMEOUT) -> Any:
        """Call browser tool.

        The explicit ``timeout`` (seconds) bounds this single call via
        ``asyncio.timeout`` so long-running browser tools complete when the
        caller raises the budget (issue #1976 / REQ-001). ``NO_TIMEOUT``
        without a configured ``params["timeout_s"]`` keeps the call
        unbounded, matching ``StreamableHttpClient`` and the SDK default.
        """
        if not self._session:
            raise RuntimeError("Not connected to Playwright server")

        try:
            logger.info(f"Calling browser tool '{tool_name}' with arguments: {arguments}")
            actual_timeout = self._resolve_call_bound(timeout)
            async with asyncio.timeout(actual_timeout):
                tool_result = await self._session.call_tool(tool_name, arguments=arguments)
            # Off the event loop: reading a PDF's text takes time.
            result_content = await asyncio.to_thread(
                extract_mcp_tool_result_content,
                tool_result,
                include_image_content=self._include_image_content,
                tool_name=tool_name,
            )
            logger.info(f"Browser tool '{tool_name}' call completed")
            return result_content
        except TimeoutError as exc:
            if actual_timeout is None:
                # Unbounded call: the error came from the session/SDK, not from
                # our asyncio.timeout wrapper — keep the original message
                # (raising a reformatted one would lose its diagnostics).
                raise
            raise TimeoutError(
                f"playwright call_tool '{tool_name}' did not complete within "
                f"{actual_timeout:g}s"
            ) from exc
        except Exception as e:
            logger.error(f"Browser tool call failed: {e}")
            raise

    async def get_tool_info(self, tool_name: str, *, timeout: float = NO_TIMEOUT) -> Optional[Any]:
        """Get specific browser tool info"""
        tools = await self.list_tools(timeout=timeout)
        for tool in tools:
            if tool.name == tool_name:
                logger.debug(f"Found browser tool info for '{tool_name}'")
                return tool
        logger.warning(f"Browser tool '{tool_name}' not found")
        return None
