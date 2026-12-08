# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host argument/result adaptation; all decisions use an already published key."""

from collections.abc import Mapping
from typing import Any

from agent_shield.tool_permission import PermissionLevel, PermissionResult, get_permission_manager
from agent_shield.tool_permission.engine import PermissionEngine


def fail_closed_permission_callback(callback):
    """Keep permission failures terminal at the callback framework boundary."""
    from functools import wraps
    from openjiuwen.core.runner.callback.errors import AbortError

    @wraps(callback)
    async def guarded(*args, **kwargs):
        try:
            return await callback(*args, **kwargs)
        except AbortError:
            raise
        except Exception as exc:
            # Do not set AbortError.cause: trigger() would rethrow that ordinary
            # exception, which an outer callback chain could then swallow.
            raise AbortError("Permission validation failed; tool execution stopped") from exc

    return guarded


_FETCH_TOOLS = {"mcp_fetch_webpage", "fetch_webpage", "web_fetch_webpage"}


def merge_permission_results(results):
    """Keep the strongest decision and all SDK warnings/external paths.

    Thin delegate over the security engine's public merge
    (``PermissionEngine.merge_results``). The previous local copy dropped
    ``risk_level`` / ``path_hits`` and raised ``KeyError`` on
    ``permission is None``; ranking stays with the security repo.
    """
    return PermissionEngine.merge_results(list(results))


async def check_tool_permission(
    tool_name: str,
    tool_args: Mapping[str, Any],
    key: str | None = None,
    *,
    config: Mapping[str, Any] | None = None,
) -> PermissionResult:
    """Expand a host fetch URL list into the SDK's scalar URL contract.

    ``config`` is the Manager's one-shot configuration; when it is given ``key``
    is ignored and nothing is registered.
    """
    manager = get_permission_manager()
    if tool_name in _FETCH_TOOLS:
        urls = tool_args.get("url")
        if isinstance(urls, list):
            if not urls or any(not isinstance(url, str) or not url.strip() for url in urls):
                return PermissionResult(PermissionLevel.DENY, "host:invalid_urls", "Invalid fetch URL list")
            results = [
                await manager.check_permission(
                    tool_name, {**tool_args, "url": url}, key, config=config
                )
                for url in urls
            ]
            return merge_permission_results(results)
    return await manager.check_permission(tool_name, tool_args, key, config=config)
