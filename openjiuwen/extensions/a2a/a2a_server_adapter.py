# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import asyncio
import ipaddress
from collections.abc import AsyncIterator, Awaitable, Callable
from threading import Thread
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI

from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.single_agent.schema.agent_result import AgentResult

try:
    from openjiuwen.extensions.a2a.a2a_server import A2AServer
except ModuleNotFoundError:
    A2AServer = None

A2AInvokeHandler = Callable[[dict[str, Any]], Awaitable[AgentResult]]
A2AStreamHandler = Callable[[dict[str, Any]], AsyncIterator[AgentResult]]


class A2AServerAdapter:
    """Adapter that boots an openjiuwen A2A server.

    start() triggers server launch, stop() shuts it down.
    """

    def __init__(
        self,
        adapter_id: str,
        *,
        version: str = "",
        agent_card: AgentCard,
        invoke_handler: A2AInvokeHandler | None = None,
        stream_handler: A2AStreamHandler | None = None,
        interface_url: str | None = None,
        rpc_url: str = "/a2a/jsonrpc/",
        rest_url: str = "/a2a/rest",
        bind_host: str | None = None,
        auth_token: str | None = None,
    ) -> None:
        if agent_card is None:
            raise ValueError("agent_card is required for A2AServerAdapter")
        self.adapter_id = adapter_id
        self.version = version
        self.agent_card = agent_card
        resolved_interface_url = (
            interface_url
            if interface_url is not None
            else getattr(agent_card, "interface_url", None)
        )
        self._protocol_binding = self._infer_protocol_binding(resolved_interface_url)
        if A2AServer is None:
            raise ModuleNotFoundError("A2A server dependencies are not available")
        self.server = A2AServer(
            agent_card=self.agent_card,
            adapter_id=adapter_id,
            invoke_handler=invoke_handler,
            stream_handler=stream_handler,
            interface_url=interface_url,
            protocol_binding=self._protocol_binding,
            rpc_url=rpc_url,
            rest_url=rest_url,
            auth_token=auth_token,
        )
        self.app: FastAPI | None = None
        self.rest_app: FastAPI | None = None
        self.active = False
        self._serve_thread: Thread | None = None
        self._serve_host, self._serve_port = self._resolve_bind_address(
            resolved_interface_url, bind_host
        )
        # CWE-306 fail closed：解析出的监听地址为非回环（如 0.0.0.0/::/公网地址）
        # 且未配置认证 token 时拒绝启动，避免服务匿名暴露到非回环网络。
        # 默认（未显式配置 bind_host）解析结果恒为回环地址，行为保持不变。
        if not self._is_loopback_host(self._serve_host) and not (auth_token or "").strip():
            raise ValueError(
                f"A2A bind host {self._serve_host!r} is not a loopback address and no "
                "auth token is configured; refusing to start (fail closed). Either "
                "configure `a2a_auth_token` (RunnerConfig) / auth_token to enforce "
                "Bearer / X-API-Key auth, or bind to a loopback address "
                "(127.0.0.1 / localhost / ::1)"
            )

    def start(self) -> None:
        """Launch the A2A server adapter and, when configured, its runtime thread."""
        if not self.active:
            self.app = self.server.build_app()
            self.rest_app = self.server.rest_app
            self.active = True
            if self._serve_thread is None:
                self._serve_thread = Thread(
                    target=self._run_server_in_thread,
                    daemon=True,
                    name=f"a2a-server-{self.adapter_id}",
                )
                self._serve_thread.start()

    async def stop(self) -> None:
        """Shut down the A2A server adapter and its runtime thread."""
        if not self.active:
            return
        await self.server.stop()
        if self._serve_thread is not None:
            await asyncio.to_thread(self._serve_thread.join, 5)
            self._serve_thread = None
        self.active = False

    def _run_server_in_thread(self) -> None:
        if self._serve_host is None or self._serve_port is None:
            return
        asyncio.run(self.server.start(host=self._serve_host, port=self._serve_port))

    @staticmethod
    def _resolve_bind_address(
        interface_url: str | None, bind_host: str | None
    ) -> tuple[str, int | None]:
        """Resolve the listen address; never inherit a non-loopback host from the
        published ``interface_url`` (CWE-306 hardening).

        Only an explicitly configured ``bind_host`` or a loopback host derived
        from ``interface_url`` may be bound; anything else falls back to the
        loopback address so the server is never exposed implicitly. An explicit
        ``bind_host`` without a resolvable port defaults to 8000.
        """
        port: int | None = None
        derived_host: str | None = None
        if interface_url:
            parsed = urlparse(interface_url)
            if parsed.hostname:
                derived_host = parsed.hostname
                port = parsed.port or 8000
        if bind_host:
            return bind_host, (port if port is not None else 8000)
        if derived_host and A2AServerAdapter._is_loopback_host(derived_host):
            return derived_host, port
        return "127.0.0.1", port

    @staticmethod
    def _is_loopback_host(host: str) -> bool:
        """Whether ``host`` is a loopback address: ``localhost`` (case-insensitive)
        or an IPv4/IPv6 loopback literal such as ``127.0.0.1``, ``::1`` or ``[::1]``.

        Fail closed: anything else — in particular hostnames that merely start
        with ``127.`` (e.g. ``127.example.com``) — is treated as non-loopback,
        so lookalike names cannot bypass the CWE-306 bind guard.
        """
        candidate = host.strip()
        if candidate.lower() == "localhost":
            return True
        if candidate.startswith("[") and candidate.endswith("]"):
            # Bracketed IPv6 literal, e.g. "[::1]".
            candidate = candidate[1:-1]
        try:
            return ipaddress.ip_address(candidate).is_loopback
        except ValueError:
            # Not an IP literal and not "localhost" -> treat as non-loopback.
            return False

    @staticmethod
    def _infer_protocol_binding(interface_url: str | None) -> str:
        if not interface_url:
            return "JSONRPC"

        parsed = urlparse(interface_url)
        path = (parsed.path or "").lower()
        if "grpc" in path:
            raise ValueError("gRPC transport is not supported.")
        if "rest" in path:
            return "HTTP+JSON"
        return "JSONRPC"
