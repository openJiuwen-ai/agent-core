# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
from abc import abstractmethod
from functools import partial
from typing import Any, List, Optional

import httpx

from openjiuwen.core.foundation.tool.mcp.base import McpServerConfig, NO_TIMEOUT
from openjiuwen.core.common.clients import BaseClient


class McpClient(BaseClient):
    __client_type__ = "mcp"

    def __init__(self, config: McpServerConfig):
        super().__init__()
        self._server_path = config.server_path
        self._server_tls_verify = config.server_tls_verify
        self._include_image_content = bool(getattr(config, "include_image_content", False))
        self._last_connect_error: Optional[BaseException] = None

    @staticmethod
    async def _list_all_tools(session: Any) -> List[Any]:
        """Follow opaque cursors within the caller's existing timeout budget."""
        from mcp.types import PaginatedRequestParams

        tools = []
        seen = set()
        page = await session.list_tools()
        while True:
            tools.extend(page.tools)
            cursor = getattr(page, "nextCursor", None)
            if cursor is None:
                return tools
            if cursor in seen:
                raise RuntimeError("MCP tools/list returned a repeated cursor")
            seen.add(cursor)
            page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor))

    def _http_client_factory_options(self) -> dict:
        """Keep the SDK's default factory unless this server explicitly opts out."""
        if self._server_tls_verify:
            return {}
        return {"httpx_client_factory": partial(httpx.AsyncClient, verify=False)}

    @abstractmethod
    async def connect(self, *, retry_times: int = 1, timeout: float = NO_TIMEOUT) -> bool:
        pass

    @abstractmethod
    async def disconnect(self, *, timeout: float = NO_TIMEOUT) -> bool:
        pass

    @abstractmethod
    async def list_tools(self, *, timeout: float = NO_TIMEOUT) -> List[Any]:
        pass

    @abstractmethod
    async def call_tool(self, tool_name, arguments: dict, *, timeout: float = NO_TIMEOUT) -> Any:
        pass

    @abstractmethod
    async def get_tool_info(self, tool_name: str, *, timeout: float = NO_TIMEOUT) -> Optional[Any]:
        pass

    @abstractmethod
    async def list_resources(self, *, timeout: float = NO_TIMEOUT) -> List[Any]:
        pass

    @abstractmethod
    async def read_resource(self, uri: str, *, timeout: float = NO_TIMEOUT) -> Any:
        pass

    async def close(self) -> bool:
        return await self.disconnect()
