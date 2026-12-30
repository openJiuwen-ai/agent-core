# coding: utf-8
"""OpenAPI client tool discovery and HTTP invocation across fastmcp versions."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
import yaml
from aiohttp import web

from openjiuwen.core.foundation.tool.mcp.base import McpServerConfig
from openjiuwen.core.foundation.tool.mcp.client.openapi_client import OpenApiClient


@pytest.mark.asyncio
async def test_openapi_client_builds_tool_description_and_calls_endpoint(tmp_path):
    try:
        import fastmcp  # noqa: F401
    except Exception as exc:
        pytest.skip(f"fastmcp is not importable in this environment: {exc}")

    async def ping(request):
        return web.json_response({
            "ok": True,
            "q": request.query.get("q"),
            "trace_id": request.match_info["trace_id"],
        })

    app = web.Application()
    app.router.add_get("/ping/{trace_id}", ping)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    spec = {
        "openapi": "3.0.3",
        "info": {"title": "Ping API", "version": "1.0.0"},
        "servers": [{"url": f"http://127.0.0.1:{port}"}],
        "paths": {
            "/tasks": {
                "post": {
                    "operationId": "create_ping",
                    "summary": "Create ping",
                    "description": "Create one ping.",
                    "requestBody": {
                        "required": True,
                        "description": "Ping payload",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["title"],
                                    "properties": {
                                        "title": {
                                            "type": "string",
                                            "description": "Ping title",
                                        },
                                        "enabled": {
                                            "type": "boolean",
                                            "description": "Ping toggle",
                                        },
                                    },
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object"}
                                }
                            },
                        }
                    },
                }
            },
            "/ping/{trace_id}": {
                "get": {
                    "operationId": "ping",
                    "summary": "Ping",
                    "description": "Return ok.",
                    "parameters": [
                        {
                            "name": "q",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string"},
                            "description": "query value",
                        },
                        {
                            "name": "trace_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                            "description": "trace identifier",
                        },
                    ],
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object"}
                                }
                            },
                        }
                    },
                }
            }
        },
    }
    spec_path = tmp_path / "openapi.yaml"
    spec_path.write_text(yaml.safe_dump(spec), encoding="utf-8")

    client = OpenApiClient(
        McpServerConfig(
            server_name="ping",
            server_path=str(spec_path),
            client_type="openapi",
        )
    )
    try:
        assert await client.connect() is True

        tools = await client.list_tools()
        tool_names = []
        for tool in tools:
            tool_names.append(tool.name)
        assert sorted(tool_names) == ["create_ping", "ping"]
        info = await client.get_tool_info("ping")
        assert info.description.startswith("Return ok.")
        assert "**Path Parameters:**" in info.description
        assert "**trace_id**: trace identifier" in info.description
        assert "q" in info.input_params["properties"]

        create_info = await client.get_tool_info("create_ping")
        assert create_info.description.startswith("Create one ping.")
        assert "**Request Body:**" in create_info.description
        assert "Ping payload (Required)" in create_info.description
        assert "**title** (Required, string): Ping title" in create_info.description
        assert "**enabled** (Optional, boolean): Ping toggle" in create_info.description

        content, structured = await client.call_tool(
            "ping", {"q": "hello", "trace_id": "trace-1"}
        )
        assert content
        assert structured["ok"] is True
        assert structured["q"] == "hello"
        assert structured["trace_id"] == "trace-1"
    finally:
        await client.disconnect()
        await runner.cleanup()


class _LegacyOpenAPITool:
    def __init__(
        self,
        *,
        name,
        route,
        client,
        director,
        description,
        parameters,
        output_schema=None,
        tags=None,
        timeout=None,
    ):
        self.name = name
        self.description = description
        self.parameters = parameters
        self.timeout = timeout


class _ModernOpenAPITool:
    def __init__(
        self,
        *,
        name,
        route,
        client,
        director,
        description,
        parameters,
        output_schema=None,
        tags=None,
    ):
        self.name = name
        self.description = description
        self.parameters = parameters


def _route():
    return SimpleNamespace(
        description="Desc",
        summary=None,
        method="get",
        path="/items",
        parameters=[],
        request_body=None,
        responses={},
        response_schemas={},
        openapi_version="3.0.3",
        flat_param_schema={"type": "object", "properties": {}},
        tags=[],
    )


@pytest.mark.asyncio
async def test_create_openapi_tool_handles_legacy_and_modern_signatures(monkeypatch):
    try:
        import fastmcp  # noqa: F401
    except Exception as exc:
        pytest.skip(f"fastmcp is not importable in this environment: {exc}")

    client = OpenApiClient(
        McpServerConfig(server_name="versions", server_path="x", client_type="openapi")
    )
    try:
        monkeypatch.setitem(
            sys.modules,
            "fastmcp.server.providers.openapi",
            SimpleNamespace(OpenAPITool=_ModernOpenAPITool),
        )
        client._create_openapi_tool(_route(), "modern", set(), 7.0)
        modern = client._tool_manager.tools["modern"]
        assert isinstance(modern, _ModernOpenAPITool)
        assert modern.description == "Desc"

        monkeypatch.setitem(sys.modules, "fastmcp.server.providers.openapi", None)
        monkeypatch.setitem(
            sys.modules,
            "fastmcp.server.openapi",
            SimpleNamespace(OpenAPITool=_LegacyOpenAPITool),
        )
        client._create_openapi_tool(_route(), "legacy", set(), 7.0)
        legacy = client._tool_manager.tools["legacy"]
        assert isinstance(legacy, _LegacyOpenAPITool)
        assert legacy.timeout == 7.0
    finally:
        await client.disconnect()
