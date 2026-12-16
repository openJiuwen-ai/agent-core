# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import asyncio
from contextlib import AsyncExitStack
from typing import Any, List, Optional

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool import McpToolCard
from openjiuwen.core.foundation.tool.mcp.base import NO_TIMEOUT
from openjiuwen.core.foundation.tool.mcp.client.stdio_client import StdioClient
from openjiuwen.harness.tools.browser_move.playwright_runtime.browser_logging import (
    browser_agent_log_info,
    browser_agent_log_warning,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime.config import (
    BROWSER_MCP_RETRY_POLICY_PARAM,
    resolve_mcp_command,
)
from ..utils.parsing import sanitize_json_schema
from .logging_utils import summarize_tool_arguments_for_log

_CLOUD_READ_ONLY_TOOLS = frozenset(
    {
        "browser_snapshot",
        "browser_take_screenshot",
        "browser_console_messages",
        "browser_network_requests",
    }
)


class BrowserMcpToolError(RuntimeError):
    """Raised on direct ``call_tool`` when a cloud MCP tool returns ``isError=True``."""

    def __init__(self, tool_name: str, content: Any) -> None:
        self.tool_name = tool_name
        self.content = content
        detail = str(content or "").strip() or "unknown MCP tool error"
        super().__init__(f"MCP tool '{tool_name}' returned isError=True: {detail}")


class BrowserMoveStdioClient(StdioClient):
    """browser_move extension of StdioClient.

    Adds timeout resolution, retryable-error detection, auto-reconnect, and
    retry/timeout wrapping around list_tools and call_tool.  Also fixes the
    missing exit-stack reset in connect/disconnect that would otherwise cause
    failures on the second connection attempt.

    Uses owner-task actor pattern to ensure async context manager enter/exit
    occur in the same task, preventing anyio CancelScope cross-task exit
    which causes CPU 100% usage.
    """

    def __init__(self, config):
        super().__init__(config)
        self._owner_task: Optional[asyncio.Task] = None
        self._owner_ready: asyncio.Event = asyncio.Event()
        self._owner_close: asyncio.Event = asyncio.Event()
        self._connect_result: Optional[bool] = None
        self._connect_exception: Optional[Exception] = None
        # Strong reference to an owner task that did not finish within
        # _force_close's cancel grace period, kept so the task object and
        # its exit stack are not GC'd while aclose() is still pending.
        self._leaked_owner_task: Optional[asyncio.Task] = None
        self._retry_policy: str = str(
            self._params.get(BROWSER_MCP_RETRY_POLICY_PARAM) or ""
        ).strip().lower()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _resolve_timeout(self, timeout: float = NO_TIMEOUT, *, default_s: float = 60.0) -> float:
        """Return an effective timeout in seconds for MCP operations."""
        try:
            configured = float(self._params.get("timeout_s", default_s))
            if configured <= 0:
                configured = default_s
        except (TypeError, ValueError):
            configured = default_s

        if timeout == NO_TIMEOUT:
            return configured

        try:
            parsed = float(timeout)
            if parsed > 0:
                return parsed
        except (TypeError, ValueError):
            pass
        return configured

    @staticmethod
    def _is_retryable_transport_error(error: Exception) -> bool:
        name = type(error).__name__.lower()
        text = str(error).lower()
        markers = (
            "closedresourceerror",
            "brokenresourceerror",
            "endofstream",
            "stream closed",
            "connection closed",
            "remoteprotocolerror",
            "readerror",
            "writeerror",
            "not connected",
            "broken pipe",
        )
        return any(marker in name or marker in text for marker in markers)

    @staticmethod
    def _normalize_tool_name(tool_name: str) -> str:
        return str(tool_name or "").rsplit(".", 1)[-1].strip().lower()

    def _can_retry_tool_call(self, tool_name: str, arguments: Any) -> bool:
        """Decide whether a failed/timed-out tool call may reconnect and retry once."""
        if self._retry_policy != "read_only_once":
            return True
        normalized = self._normalize_tool_name(tool_name)
        if normalized in _CLOUD_READ_ONLY_TOOLS:
            return True
        if normalized == "browser_tabs":
            action = arguments.get("action") if isinstance(arguments, dict) else None
            return isinstance(action, str) and action.strip().lower() == "list"
        return False

    async def _reconnect(self, *, timeout: float = NO_TIMEOUT) -> bool:
        await self.disconnect(timeout=timeout)
        return await self.connect(timeout=timeout)

    # ------------------------------------------------------------------
    # Overrides — include exit-stack reset fix missing from base class
    # ------------------------------------------------------------------

    async def _run_owner(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        try:
            try:
                valid_handlers = {"strict", "ignore", "replace"}
                handler = self._params.get("encoding_error_handler", "strict")
                if handler not in valid_handlers:
                    handler = "strict"
                raw_command = self._params.get("command")
                raw_cwd = self._params.get("cwd")
                resolved_command = raw_command
                if isinstance(raw_command, str) and raw_command.strip():
                    resolved_command, _ = resolve_mcp_command(raw_command, cwd=raw_cwd)
                params = StdioServerParameters(
                    command=resolved_command,
                    args=self._params.get("args"),
                    env=self._params.get("env"),
                    cwd=raw_cwd,
                    encoding_error_handler=handler,
                )
                self._exit_stack = AsyncExitStack()
                self._client = stdio_client(params)
                self._read, self._write = await self._exit_stack.enter_async_context(self._client)
                self._session = await self._exit_stack.enter_async_context(
                    ClientSession(self._read, self._write, sampling_callback=None)
                )
                connect_timeout = self._resolve_timeout(default_s=30.0)
                await asyncio.wait_for(self._session.initialize(), timeout=connect_timeout)
                self._is_disconnected = False
                self._connect_result = True
                logger.info("Stdio client connected successfully")
            except asyncio.TimeoutError as e:
                self._connect_result = False
                self._connect_exception = e
                logger.error(f"Stdio connection timed out: {e}")
            except Exception as e:
                self._connect_result = False
                self._connect_exception = e
                logger.error(f"Stdio connection failed: {e}")
            finally:
                self._owner_ready.set()

            try:
                await asyncio.wait_for(self._owner_close.wait(), timeout=3600.0)
            except asyncio.TimeoutError:
                logger.warning("Stdio client owner task timeout waiting for close signal")
            except asyncio.CancelledError:
                logger.info("Stdio client owner task cancelled")
            except Exception as e:
                logger.error(f"Stdio client owner task wait error: {e}")
        finally:
            try:
                await self._exit_stack.aclose()
                logger.info("Stdio client disconnected successfully")
                self._is_disconnected = True
            except Exception as e:
                logger.error(f"Stdio disconnection failed: {e}")
                self._is_disconnected = True
            finally:
                self._owner_task = None
                self._session = None
                self._client = None
                self._read = None
                self._write = None
                self._exit_stack = AsyncExitStack()
                # Owner task completed its own aclose() — no leak for this run.
                self._leaked_owner_task = None

    async def connect(self, *, timeout: float = NO_TIMEOUT) -> bool:
        """Establish Stdio connection to the tool server."""
        if self._owner_task is not None:
            logger.warning("Stdio client already connecting or connected")
            return False

        self._connect_result = None
        self._connect_exception = None
        self._owner_ready.clear()
        self._owner_close.clear()

        self._owner_task = asyncio.create_task(self._run_owner())

        try:
            if timeout == NO_TIMEOUT:
                await self._owner_ready.wait()
            else:
                await asyncio.wait_for(self._owner_ready.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.error(f"Stdio connection timeout")
            await self._force_close()
            return False

        if self._connect_exception is not None:
            await self._force_close()
            return False

        return self._connect_result is True

    async def disconnect(self, *, timeout: float = NO_TIMEOUT) -> bool:
        """Close Stdio connection."""
        if self._is_disconnected:
            logger.info("Stdio client already disconnected")
            return True
        if self._owner_task is None:
            logger.info("Stdio client not connected")
            return True

        self._owner_close.set()

        try:
            if timeout == NO_TIMEOUT:
                await self._owner_task
            else:
                await asyncio.wait_for(self._owner_task, timeout=timeout)
        except asyncio.TimeoutError:
            logger.error(f"Stdio disconnect timeout")
            await self._force_close()
            return False
        except asyncio.CancelledError:
            logger.error(f"Stdio disconnect cancelled")
            await self._force_close()
            raise
        except Exception as e:
            logger.error(f"Stdio disconnect exception: {e}")
            return False

        self._owner_task = None
        return self._is_disconnected

    async def _force_close(self):
        leaked_owner_task: Optional[asyncio.Task] = None
        if self._owner_task and not self._owner_task.done():
            self._owner_close.set()
            try:
                await asyncio.wait_for(self._owner_task, timeout=5.0)
            except asyncio.TimeoutError:
                self._owner_task.cancel()
                try:
                    await asyncio.wait_for(self._owner_task, timeout=2.0)
                except asyncio.CancelledError:
                    logger.warning(
                        "Stdio client owner task was cancelled during graceful close"
                    )
                except Exception as e:
                    logger.warning(
                        "Stdio client owner task close raised exception: %r", e
                    )
                # Owner task did not finish within cancel grace period — it may
                # still be stuck inside _exit_stack.aclose() (e.g., subprocess
                # stdin closure blocked). Keep a strong reference so the task
                # object is not GC'd while we clear our handle, and surface a
                # warning so operators can detect subprocess pipe leaks.
                if not self._owner_task.done():
                    leaked_owner_task = self._owner_task
                    logger.warning(
                        "Stdio client owner task did not terminate after cancel; "
                        "subprocess pipe may leak. task=%r",
                        leaked_owner_task,
                    )
            except (asyncio.CancelledError, Exception):
                pass
        self._owner_task = None
        self._session = None
        self._client = None
        self._read = None
        self._write = None
        # Reset the exit stack so a subsequent connect() starts fresh; the
        # leaked owner task (if any) still holds the old stack and will run
        # its own aclose() independently.
        self._exit_stack = AsyncExitStack()
        self._leaked_owner_task = leaked_owner_task
        self._is_disconnected = True

    async def list_tools(self, *, timeout: float = NO_TIMEOUT) -> List[Any]:
        """List available tools via Stdio, with auto-reconnect and timeout."""
        if not self._session:
            connected = await self._reconnect(timeout=timeout)
            if not connected:
                raise RuntimeError("Not connected to Stdio server")

        effective_timeout = self._resolve_timeout(timeout)
        for attempt in range(2):
            try:
                tools_response = await asyncio.wait_for(
                    self._session.list_tools(),
                    timeout=effective_timeout,
                )
                tools_list = [
                    McpToolCard(
                        name=tool.name,
                        server_name=self._name,
                        description=getattr(tool, "description", ""),
                        input_params=sanitize_json_schema(getattr(tool, "inputSchema", {})),
                    )
                    for tool in tools_response.tools
                ]
                logger.info(f"Retrieved {len(tools_list)} tools from Stdio server")
                return tools_list
            except asyncio.TimeoutError as e:
                if attempt == 0:
                    logger.warning(
                        f"Stdio list_tools timed out after {effective_timeout:.1f}s, retrying after reconnect"
                    )
                    connected = await self._reconnect(timeout=effective_timeout)
                    if connected:
                        continue
                logger.error(f"Stdio list_tools timed out after {effective_timeout:.1f}s")
                raise RuntimeError(
                    f"Stdio list_tools timed out after {effective_timeout:.1f}s"
                ) from e
            except Exception as e:
                if attempt == 0 and self._is_retryable_transport_error(e):
                    logger.warning(
                        f"Stdio list_tools retry after reconnect: type={type(e).__name__}, repr={e!r}"
                    )
                    connected = await self._reconnect(timeout=timeout)
                    if connected:
                        continue
                logger.error(f"Failed to list tools via Stdio: {e}")
                raise

    @staticmethod
    def _extract_tool_result_content(tool_result: Any) -> Any:
        result_content = None
        content = getattr(tool_result, "content", None)
        if content and len(content) > 0:
            chunks = []
            for item in content:
                text = getattr(item, "text", None)
                if text:
                    chunks.append(text)
                    continue

                uri = getattr(item, "uri", None)
                if uri:
                    chunks.append(str(uri))
                    continue

                data = getattr(item, "data", None)
                if data is not None:
                    mime = (
                        getattr(item, "mimeType", None)
                        or getattr(item, "mime_type", None)
                        or "application/octet-stream"
                    )
                    chunks.append(f"[binary content: {mime}]")
                    continue

                chunks.append(str(item))

            if chunks:
                result_content = "\n".join(chunks)
        return result_content

    async def _call_tool_with_meta_impl(
        self,
        tool_name: str,
        arguments: dict,
        *,
        timeout: float = NO_TIMEOUT,
    ) -> tuple[Any, bool]:
        """Call tool via Stdio, preserving MCP ``isError`` and enforcing retry policy."""
        if not self._session:
            connected = await self._reconnect(timeout=timeout)
            if not connected:
                raise RuntimeError("Not connected to Stdio server")

        effective_timeout = self._resolve_timeout(timeout)
        can_retry = self._can_retry_tool_call(tool_name, arguments)
        max_attempts = 2 if can_retry else 1
        for attempt in range(max_attempts):
            try:
                browser_agent_log_info(
                    f"Calling tool '{tool_name}' via Stdio with arguments_summary: "
                    f"{summarize_tool_arguments_for_log(tool_name, arguments)}"
                )
                tool_result = await asyncio.wait_for(
                    self._session.call_tool(tool_name, arguments=arguments),
                    timeout=effective_timeout,
                )
                result_content = self._extract_tool_result_content(tool_result)
                is_error = bool(getattr(tool_result, "isError", False))
                browser_agent_log_info(
                    f"Tool '{tool_name}' call completed via Stdio (is_error={is_error})"
                )
                return result_content, is_error
            except asyncio.TimeoutError as e:
                if can_retry and attempt == 0:
                    browser_agent_log_warning(
                        f"Stdio tool call '{tool_name}' timed out after"
                        f" {effective_timeout:.1f}s, retrying after reconnect"
                    )
                    connected = await self._reconnect(timeout=effective_timeout)
                    if connected:
                        continue
                logger.error(
                    "Tool call timed out via Stdio: tool=%s, timeout=%.1fs",
                    tool_name,
                    effective_timeout,
                )
                if self._retry_policy == "read_only_once" and not can_retry:
                    raise RuntimeError(
                        f"Stdio tool call timed out for '{tool_name}' after {effective_timeout:.1f}s "
                        "(operation outcome unknown; automatic retry disabled)"
                    ) from e
                raise RuntimeError(
                    f"Stdio tool call timed out for '{tool_name}' after {effective_timeout:.1f}s"
                ) from e
            except Exception as e:
                if can_retry and attempt == 0 and self._is_retryable_transport_error(e):
                    browser_agent_log_warning(
                        f"Stdio tool call '{tool_name}' retry after reconnect: type={type(e).__name__}, repr={e!r}"
                    )
                    connected = await self._reconnect(timeout=timeout)
                    if connected:
                        continue
                logger.error(
                    "Tool call failed via Stdio: type=%s, repr=%r",
                    type(e).__name__,
                    e,
                    exc_info=True,
                )
                if self._retry_policy == "read_only_once" and not can_retry:
                    raise RuntimeError(
                        f"Stdio tool call failed for '{tool_name}' "
                        f"(operation outcome unknown; automatic retry disabled): {type(e).__name__}: {e!r}"
                    ) from e
                raise RuntimeError(
                    f"Stdio tool call failed for '{tool_name}': {type(e).__name__}: {e!r}"
                ) from e
        raise RuntimeError(f"Stdio tool call failed for '{tool_name}': exhausted attempts")

    async def call_tool_with_meta(
        self,
        tool_name: str,
        arguments: dict,
        *,
        timeout: float = NO_TIMEOUT,
    ) -> tuple[Any, bool]:
        """Call tool via Stdio and return ``(result_content, is_error)``."""
        return await self._call_tool_with_meta_impl(tool_name, arguments, timeout=timeout)

    async def call_tool(self, tool_name: str, arguments: dict, *, timeout: float = NO_TIMEOUT) -> Any:
        """Call tool via Stdio, with auto-reconnect, timeout, and multi-content extraction."""
        result_content, is_error = await self._call_tool_with_meta_impl(
            tool_name,
            arguments,
            timeout=timeout,
        )
        if self._retry_policy == "read_only_once" and is_error:
            raise BrowserMcpToolError(tool_name, result_content)
        return result_content

    async def get_tool_info(self, tool_name: str, *, timeout: float = NO_TIMEOUT) -> Optional[Any]:
        """Get specific tool info via Stdio."""
        tools = await self.list_tools(timeout=timeout)
        for tool in tools:
            if tool.name == tool_name:
                logger.debug(f"Found tool info for '{tool_name}' via Stdio")
                return tool
        logger.warning(f"Tool '{tool_name}' not found via Stdio")
        return None

    async def ping(self, *, timeout: float = 5.0) -> bool:
        """Return True if the stdio subprocess is still responsive."""
        if not self._session:
            return False
        try:
            await asyncio.wait_for(self._session.list_tools(), timeout=timeout)
            return True
        except Exception:
            return False
