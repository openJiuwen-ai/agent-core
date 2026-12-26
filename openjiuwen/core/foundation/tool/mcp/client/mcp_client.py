# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
from abc import abstractmethod
from functools import partial
from typing import Any, List, Optional

import httpx

from openjiuwen.core.foundation.tool.mcp.base import McpServerConfig, NO_TIMEOUT
from openjiuwen.core.common.clients import BaseClient
from openjiuwen.core.foundation.tool.mcp.tls import resolve_mcp_tls_verify


class McpClient(BaseClient):
    __client_type__ = "mcp"

    def __init__(self, config: McpServerConfig):
        super().__init__()
        self._server_path = config.server_path
        self._server_tls_verify = config.server_tls_verify
        self._tls_verify = resolve_mcp_tls_verify(config)
        self._include_image_content = bool(getattr(config, "include_image_content", False))
        self._last_connect_error: Optional[BaseException] = None

    def _http_client_factory_options(self) -> dict:
        """Keep the SDK factory for the default trust policy."""
        if self._tls_verify is True:
            return {}
        return {"httpx_client_factory": partial(httpx.AsyncClient, verify=self._tls_verify)}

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
