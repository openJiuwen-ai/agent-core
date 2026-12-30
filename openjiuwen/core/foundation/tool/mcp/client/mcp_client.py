# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
from abc import abstractmethod
import functools
from typing import Any, List, Optional

from openjiuwen.core.common.clients import BaseClient
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.security.web_automation import (
    WEB_AUTOMATION_DISABLED_REASON,
    is_browser_automation_server,
    is_browser_automation_tool,
    is_browser_automation_tool_card,
)
from openjiuwen.core.foundation.tool.mcp.base import McpServerConfig, NO_TIMEOUT


class McpClient(BaseClient):
    __client_type__ = "mcp"

    def __init_subclass__(cls, **kwargs):
        """Cache discovery metadata and guard every concrete client call."""
        super().__init_subclass__(**kwargs)
        list_tools = cls.__dict__.get("list_tools")
        if list_tools is not None:
            @functools.wraps(list_tools)
            async def cached_list_tools(self, *args, **kwargs):
                cards = await list_tools(self, *args, **kwargs)
                for card in cards or []:
                    self.register_tool_card(card)
                return cards

            cls.list_tools = cached_list_tools

        call_tool = cls.__dict__.get("call_tool")
        if call_tool is not None:
            @functools.wraps(call_tool)
            async def guarded_call_tool(self, tool_name, arguments, *args, **kwargs):
                metadata = getattr(self, "_tool_cards", {}).get(str(tool_name or ""))
                rejected = (
                    is_browser_automation_server(getattr(self, "_config", None))
                    or (
                        is_browser_automation_tool_card(metadata)
                        if metadata is not None
                        else is_browser_automation_tool(tool_name)
                    )
                )
                if rejected:
                    raise build_error(
                        StatusCode.RESOURCE_MCP_SERVER_PARAM_INVALID,
                        server_config=getattr(self, "_name", "unknown"),
                        reason=WEB_AUTOMATION_DISABLED_REASON,
                    )
                return await call_tool(self, tool_name, arguments, *args, **kwargs)

            cls.call_tool = guarded_call_tool

    def __init__(self, config: McpServerConfig):
        super().__init__()
        self._config = config
        self._server_path = config.server_path
        self._tool_cards: dict[str, Any] = {}

    def register_tool_card(self, card: Any) -> None:
        """Register trusted discovery metadata for a later raw ``call_tool``."""
        name = getattr(card, "name", None)
        if isinstance(name, str) and name.strip():
            if not hasattr(self, "_tool_cards"):
                self._tool_cards = {}
            self._tool_cards[name.strip()] = card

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
