#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import asyncio
import base64
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from openjiuwen.core.foundation.tool import McpServerConfig, McpToolCard
from openjiuwen.core.foundation.tool.auth.auth import ToolAuthResult
from openjiuwen.core.foundation.tool.auth.auth_callback import AuthHeaderAndQueryProvider
from openjiuwen.core.foundation.tool.mcp.base import NO_TIMEOUT, extract_mcp_tool_result_content
from openjiuwen.core.foundation.tool.mcp.client.streamable_http_client import (
    StreamableHttpClient,
)
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.resources_manager.resource_manager import ResourceMgr
from openjiuwen.core.runner.resources_manager.tool_manager import ToolMgr
from tests.unit_tests.fixtures.slow_pdf_text import SlowPdfText
from tests.unit_tests.fixtures.tiny_pdf import damaged_pdf, tiny_pdf


class TestStreamableHttpClient(unittest.IsolatedAsyncioTestCase):
    async def test_tls_factory_is_scoped_to_explicitly_configured_server(self):
        config = McpServerConfig(server_name="example", server_path="https://example.test/mcp")
        for value in (True, None, "false", 0):
            config.params["server_tls_verify"] = value
            self.assertEqual(StreamableHttpClient(config)._http_client_factory_options(), {})
        config.params["server_tls_verify"] = False
        with patch("httpx.AsyncClient", autospec=True) as constructor:
            factory = StreamableHttpClient(config)._http_client_factory_options()["httpx_client_factory"]
            factory(headers={"X-Test": "1"}, timeout=5, auth=None)
            constructor.assert_called_once_with(verify=False, headers={"X-Test": "1"}, timeout=5, auth=None)

    async def test_connect_with_new_streamable_http_client_signature(self):
        provider = AuthHeaderAndQueryProvider({"Authorization": "Bearer token"}, {"ak": "key"})
        captured = {}

        class FakeTransportContext:
            async def __aenter__(self):
                return "reader", "writer", "unused"

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class FakeClientSession:
            def __init__(self, read, write, sampling_callback=None):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def initialize(self):
                pass

        def fake_streamable_http_client(url, *, http_client=None, terminate_on_close=True):
            captured.update(url=url, http_client=http_client, terminate_on_close=terminate_on_close)
            return FakeTransportContext()

        fake_mcp = types.ModuleType("mcp")
        fake_mcp.ClientSession = FakeClientSession
        fake_mcp_client = types.ModuleType("mcp.client")
        fake_streamable_http = types.ModuleType("mcp.client.streamable_http")
        fake_streamable_http.streamable_http_client = fake_streamable_http_client
        fake_mcp_client.streamable_http = fake_streamable_http

        with (
            patch.dict(sys.modules, {
                "mcp": fake_mcp,
                "mcp.client": fake_mcp_client,
                "mcp.client.streamable_http": fake_streamable_http,
            }),
            patch.object(Runner.callback_framework, "trigger", AsyncMock(return_value=[
                ToolAuthResult(success=True, auth_data={"auth_provider": provider})
            ])),
        ):
            client = StreamableHttpClient("http://127.0.0.1:8930/mcp", "test-server")
            self.assertTrue(await client.connect(timeout=12.5))
            self.assertEqual(captured["url"], "http://127.0.0.1:8930/mcp")
            http_client = captured["http_client"]
            self.assertIsInstance(http_client, httpx.AsyncClient)
            self.assertIs(http_client.auth, provider)
            self.assertEqual(http_client.timeout.connect, 12.5)
            self.assertEqual(http_client.timeout.read, 300.0)
            self.assertTrue(http_client.follow_redirects)
            self.assertTrue(captured["terminate_on_close"])
            self.assertTrue(await client.disconnect())
            self.assertTrue(http_client.is_closed)

    async def test_connect_list_call_disconnect_lifecycle(self):
        call_args = {}

        class FakeTransportContext:
            async def __aenter__(self):
                return "reader", "writer", "unused"

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class FakeClientSession:
            def __init__(self, read, write, sampling_callback=None):
                self._read = read
                self._write = write
                self._sampling_callback = sampling_callback
                self._initialized = False

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def initialize(self):
                self._initialized = True

            async def list_tools(self):
                return SimpleNamespace(
                    tools=[
                        SimpleNamespace(
                            name="browser_navigate",
                            description="Navigate page",
                            inputSchema={"type": "object"},
                        ),
                        SimpleNamespace(
                            name="browser_extract_text",
                            description="Extract page text",
                            inputSchema={"type": "object"},
                        ),
                    ]
                )

            async def call_tool(self, tool_name, arguments):
                return SimpleNamespace(
                    content=[
                        SimpleNamespace(text=f"ok:{tool_name}:{arguments.get('url', '')}")
                    ]
                )

        def fake_streamablehttp_client(server_path, timeout, auth=None):
            call_args["server_path"] = server_path
            call_args["timeout"] = timeout
            call_args["auth"] = auth
            return FakeTransportContext()

        fake_mcp = types.ModuleType("mcp")
        fake_mcp.ClientSession = FakeClientSession
        fake_mcp_client = types.ModuleType("mcp.client")
        fake_streamable_http = types.ModuleType("mcp.client.streamable_http")
        fake_streamable_http.streamablehttp_client = fake_streamablehttp_client
        fake_mcp_client.streamable_http = fake_streamable_http

        with (
            patch.dict(sys.modules, {
                "mcp": fake_mcp,
                "mcp.client": fake_mcp_client,
                "mcp.client.streamable_http": fake_streamable_http,
            }),
            patch.object(Runner.callback_framework, "trigger", AsyncMock(return_value=[
                ToolAuthResult(success=True, auth_data={"auth_provider": AuthHeaderAndQueryProvider(
                    {"Authorization": "Bearer token"}, {"ak": "demo-ak"}
                )})
            ])),
        ):
            client = StreamableHttpClient(
                "http://127.0.0.1:8930/mcp",
                "test-server",
                auth_headers={"Authorization": "Bearer token"},
                auth_query_params={"ak": "demo-ak"},
            )
            connected = await client.connect()
            self.assertTrue(connected)
            self.assertEqual(call_args["server_path"], "http://127.0.0.1:8930/mcp")
            self.assertEqual(call_args["timeout"], 60.0)
            self.assertIsInstance(call_args["auth"], AuthHeaderAndQueryProvider)

            tools = await client.list_tools()
            self.assertEqual(len(tools), 2)
            self.assertEqual(tools[0].name, "browser_navigate")
            self.assertEqual(tools[1].description, "Extract page text")

            result = await client.call_tool("browser_navigate", {"url": "https://example.com"})
            self.assertEqual(result, "ok:browser_navigate:https://example.com")

            tool_info = await client.get_tool_info("browser_extract_text")
            self.assertIsNotNone(tool_info)
            self.assertEqual(tool_info.name, "browser_extract_text")

            missing_info = await client.get_tool_info("missing")
            self.assertIsNone(missing_info)

            disconnected = await client.disconnect()
            self.assertTrue(disconnected)

    async def test_connect_returns_false_on_error(self):
        def fake_streamablehttp_client(*args, **kwargs):
            raise RuntimeError("connection failed")

        fake_mcp = types.ModuleType("mcp")
        fake_mcp.ClientSession = object
        fake_mcp_client = types.ModuleType("mcp.client")
        fake_streamable_http = types.ModuleType("mcp.client.streamable_http")
        fake_streamable_http.streamable_http_client = fake_streamablehttp_client
        fake_mcp_client.streamable_http = fake_streamable_http

        with patch.dict(
            sys.modules,
            {
                "mcp": fake_mcp,
                "mcp.client": fake_mcp_client,
                "mcp.client.streamable_http": fake_streamable_http,
            },
            clear=False,
        ):
            client = StreamableHttpClient("http://127.0.0.1:8930/mcp", "test-server")
            connected = await client.connect(timeout=10.0)
            self.assertFalse(connected)

    async def test_auth_provider_adds_headers_and_query(self):
        provider = AuthHeaderAndQueryProvider(
            auth_headers={"Authorization": "Bearer x"},
            auth_query_params={"ak": "demo-ak"},
        )
        request = httpx.Request("GET", "https://example.com/sse?existing=1")

        flow = provider.async_auth_flow(request)
        signed_request = await anext(flow)
        await flow.aclose()

        self.assertEqual(signed_request.headers["Authorization"], "Bearer x")
        self.assertEqual(signed_request.url.params["existing"], "1")
        self.assertEqual(signed_request.url.params["ak"], "demo-ak")


class TestStreamableHttpResourceManagerIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.resource_mgr = ResourceMgr()
        # Browser extensions may replace the factory without changing the registry.
        self.client_class = type(ToolMgr._create_client(  # pylint: disable=protected-access
            McpServerConfig(
                server_name="streamable-server",
                server_path="http://127.0.0.1:8930/mcp",
                client_type="streamable-http",
            ),
        ))
        # Browser runtime tests may replace this process-wide factory; keep this
        # integration suite bound to the client class selected from the registry.
        self._client_factory_patcher = patch.object(
            ToolMgr,
            "_create_client",
            new=staticmethod(lambda config: self.client_class(config=config)),
        )
        self._client_factory_patcher.start()
        self.addCleanup(self._client_factory_patcher.stop)

    async def asyncTearDown(self):
        await self.resource_mgr.release()

    async def test_mcp_server_streamable_http_lifecycle(self):
        mock_tools = [
            McpToolCard(
                name="browser_navigate",
                server_name="streamable-server",
                description="Navigate to URL",
                input_params={
                    "type": "object",
                    "properties": {"url": {"type": "string"}},
                    "required": ["url"],
                },
            ),
            McpToolCard(
                name="browser_extract_text",
                server_name="streamable-server",
                description="Extract text",
                input_params={
                    "type": "object",
                    "properties": {"selector": {"type": "string"}},
                    "required": ["selector"],
                },
            ),
        ]
        mock_tool_result = "navigation completed"
        test_inputs = {"url": "https://example.com"}

        with (
            patch.object(self.client_class, "connect", AsyncMock(return_value=True)),
            patch.object(self.client_class, "disconnect", AsyncMock(return_value=True)),
            patch.object(self.client_class, "list_tools", AsyncMock(return_value=mock_tools)),
            patch.object(self.client_class, "call_tool", AsyncMock(return_value=mock_tool_result)) as mock_call_tool,
        ):
            mcp_server_config = McpServerConfig(
                server_name="streamable-server",
                server_path="http://127.0.0.1:8930/mcp",
                client_type="streamable-http",
            )

            add_result = await self.resource_mgr.add_mcp_server(mcp_server_config)
            self.assertTrue(add_result.is_ok())

            tool_infos = await self.resource_mgr.get_mcp_tool_infos(server_name="streamable-server")
            self.assertEqual(len(tool_infos), 2)
            self.assertSetEqual({item.name for item in tool_infos}, {"browser_navigate", "browser_extract_text"})

            tools = await self.resource_mgr.get_mcp_tool(name="browser_navigate", server_name="streamable-server")
            self.assertEqual(len(tools), 1)
            self.assertIsNotNone(tools[0])

            result = await tools[0].invoke(test_inputs)
            self.assertEqual(result, {"result": mock_tool_result})
            mock_call_tool.assert_awaited_once_with(tool_name="browser_navigate", arguments=test_inputs)

            remove_results = await self.resource_mgr.remove_mcp_server(server_name="streamable-server")
            self.assertEqual(len(remove_results), 1)
            self.assertTrue(remove_results[0].is_ok())

            remaining_infos = await self.resource_mgr.get_mcp_tool_infos(server_name="streamable-server")
            self.assertEqual(remaining_infos, [])

    async def test_mcp_tool_drops_missing_optional_arguments(self):
        mock_tools = [
            McpToolCard(
                name="browser_type",
                server_name="streamable-server",
                description="Type text",
                input_params={
                    "type": "object",
                    "properties": {
                        "ref": {"type": "string"},
                        "text": {"type": "string"},
                        "submit": {"type": "boolean"},
                        "slowly": {"type": "boolean"},
                    },
                    "required": ["ref", "text"],
                },
            )
        ]

        with (
            patch.object(self.client_class, "connect", AsyncMock(return_value=True)),
            patch.object(self.client_class, "disconnect", AsyncMock(return_value=True)),
            patch.object(self.client_class, "list_tools", AsyncMock(return_value=mock_tools)),
            patch.object(self.client_class, "call_tool", AsyncMock(return_value="typed")) as mock_call_tool,
        ):
            mcp_server_config = McpServerConfig(
                server_name="streamable-server",
                server_path="http://127.0.0.1:8930/mcp",
                client_type="streamable-http",
            )

            add_result = await self.resource_mgr.add_mcp_server(mcp_server_config)
            self.assertTrue(add_result.is_ok())

            tools = await self.resource_mgr.get_mcp_tool(name="browser_type", server_name="streamable-server")
            result = await tools[0].invoke({"ref": "q", "text": "wireless mouse"})

            self.assertEqual(result, {"result": "typed"})
            mock_call_tool.assert_awaited_once_with(
                tool_name="browser_type",
                arguments={"ref": "q", "text": "wireless mouse"},
            )

    async def test_mcp_tool_preserves_empty_object_arguments(self):
        mock_tools = [
            McpToolCard(
                name="browser_snapshot",
                server_name="streamable-server",
                description="Capture accessibility snapshot",
                input_params={
                    "type": "object",
                    "properties": {
                        "filename": {"type": "string"},
                        "depth": {"type": "number"},
                    },
                    "additionalProperties": False,
                },
            )
        ]

        with (
            patch.object(self.client_class, "connect", AsyncMock(return_value=True)),
            patch.object(self.client_class, "disconnect", AsyncMock(return_value=True)),
            patch.object(self.client_class, "list_tools", AsyncMock(return_value=mock_tools)),
            patch.object(self.client_class, "call_tool", AsyncMock(return_value="snapshotted")) as mock_call_tool,
        ):
            mcp_server_config = McpServerConfig(
                server_name="streamable-server",
                server_path="http://127.0.0.1:8930/mcp",
                client_type="streamable-http",
            )

            add_result = await self.resource_mgr.add_mcp_server(mcp_server_config)
            self.assertTrue(add_result.is_ok())

            tools = await self.resource_mgr.get_mcp_tool(name="browser_snapshot", server_name="streamable-server")
            result = await tools[0].invoke({})

            self.assertEqual(result, {"result": "snapshotted"})
            mock_call_tool.assert_awaited_once_with(
                tool_name="browser_snapshot",
                arguments={},
            )


class _FactorySelectedStreamableHttpClient(StreamableHttpClient):
    __client_name__ = None

    async def list_tools(self, *, timeout=NO_TIMEOUT):  # noqa: ASYNC109 -- matches the MCP client interface
        raise AssertionError("The factory-selected client's list_tools must be mocked")


class TestStreamableHttpCustomClientResourceManagerIntegration(TestStreamableHttpResourceManagerIntegration):
    async def asyncSetUp(self):
        self.enterContext(patch.object(
            ToolMgr, "_create_client", staticmethod(_FactorySelectedStreamableHttpClient),
        ))
        await super().asyncSetUp()
        self.assertIs(self.client_class, _FactorySelectedStreamableHttpClient)


class TestMcpToolResultExtraction(unittest.TestCase):
    def test_image_content_returns_compact_description(self):
        tool_result = SimpleNamespace(content=[SimpleNamespace(mimeType="image/png", data="abc123")])

        result = extract_mcp_tool_result_content(tool_result)

        self.assertEqual(result, "[image content: image/png, 6 base64 chars]")

    def test_audio_and_binary_resources_become_attachments_not_base64_text(self):
        from mcp.types import AudioContent, BlobResourceContents, CallToolResult, EmbeddedResource, TextContent

        from openjiuwen.core.foundation.tool import McpToolResult

        wav = base64.b64encode(b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(20)).decode()
        pdf = base64.b64encode(tiny_pdf("The code is K7-QX2")).decode()
        content = [
            TextContent(type="text", text="Fetched."),
            AudioContent(type="audio", data=wav, mimeType="audio/wav"),
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(uri="file:///data/q3.pdf", mimeType="application/pdf", blob=pdf),
            ),
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(uri="file:///logo.png", mimeType="image/png", blob="abc123"),
            ),
        ]

        result = extract_mcp_tool_result_content(CallToolResult(content=content), tool_name="fetch_files")
        failed = extract_mcp_tool_result_content(CallToolResult(content=content, isError=True), tool_name="fetch_files")

        self.assertIsInstance(result, McpToolResult)
        self.assertEqual(result.data["content"], "Fetched.\n\n[image content: image/png, 6 base64 chars]")
        self.assertEqual(
            [(item["type"], item["source_path"], item["filename"]) for item in result.data["multimodal"]],
            [("audio", "fetch_files", "fetch_files.wav"), ("file", "file:///data/q3.pdf", "q3.pdf")],
        )
        self.assertEqual(result.data["multimodal"][1]["data_url"], f"data:application/pdf;base64,{pdf}")
        self.assertFalse(failed.success)
        self.assertEqual(failed.data, result.data)

    def test_a_damaged_pdf_resource_becomes_an_attachment_without_text(self):
        from mcp.types import BlobResourceContents, CallToolResult, EmbeddedResource, TextContent

        pdf = base64.b64encode(damaged_pdf("The code is K7")).decode()
        resource = BlobResourceContents(uri="file:///data/q3.pdf", mimeType="application/pdf", blob=pdf)
        content = [TextContent(type="text", text="Fetched."), EmbeddedResource(type="resource", resource=resource)]

        result = extract_mcp_tool_result_content(CallToolResult(content=content), tool_name="fetch_files")

        self.assertTrue(result.success)
        self.assertEqual(result.data["content"], "Fetched.")
        [report] = result.data["multimodal"]
        self.assertEqual((report["filename"], report.get("text")), ("q3.pdf", None))

    def test_no_content_returns_none(self):
        tool_result = SimpleNamespace(content=[])

        self.assertIsNone(extract_mcp_tool_result_content(tool_result))

    def test_explicit_error_without_content_retains_failure(self):
        from mcp.types import CallToolResult

        from openjiuwen.core.foundation.tool import McpToolResult

        result = extract_mcp_tool_result_content(CallToolResult(content=[], isError=True))

        self.assertIsInstance(result, McpToolResult)
        self.assertFalse(result.success)
        self.assertEqual(result.data, {"result": None})
        self.assertTrue(result.error)

    def test_explicit_error_retains_single_non_text_payload(self):
        from mcp.types import ResourceLink

        from openjiuwen.core.foundation.tool import McpToolResult

        class OpaqueContent:
            def __str__(self):
                return "No details available"

        cases = [
            (
                ResourceLink(type="resource_link", uri="file:///error.txt", name="Error details"),
                {"type": "resource_link", "uri": "file:///error.txt", "name": "Error details"},
            ),
            (OpaqueContent(), "No details available"),
        ]
        for content, expected in cases:
            with self.subTest(content_type=type(content).__name__):
                # Preserve each existing successful conversion, including its data type.
                successful = extract_mcp_tool_result_content(SimpleNamespace(content=[content], isError=False))
                failed = extract_mcp_tool_result_content(SimpleNamespace(content=[content], isError=True))

                self.assertIsInstance(failed, McpToolResult)
                self.assertFalse(failed.success)
                self.assertEqual(failed.data, {"result": successful})
                self.assertTrue(failed.error)
                if isinstance(expected, dict):
                    self.assertEqual({key: str(value) for key, value in successful.items()}, expected)
                else:
                    self.assertEqual(successful, expected)

    def test_error_shaped_success_text_keeps_legacy_value(self):
        from mcp.types import CallToolResult, TextContent

        message = "### Error\nAn example error shown in the documentation."
        raw = CallToolResult(content=[TextContent(type="text", text=message)], isError=False)

        self.assertEqual(extract_mcp_tool_result_content(raw), message)


class TestMcpToolResultOffTheEventLoop(unittest.IsolatedAsyncioTestCase):
    async def test_every_client_reads_a_pdf_off_the_event_loop(self):
        from mcp.types import BlobResourceContents, CallToolResult, EmbeddedResource

        from openjiuwen.core.foundation.tool import attachments
        from openjiuwen.core.foundation.tool.mcp.client.playwright_client import PlaywrightClient
        from openjiuwen.core.foundation.tool.mcp.client.sse_client import SseClient
        from openjiuwen.core.foundation.tool.mcp.client.stdio_client import StdioClient

        pdf = base64.b64encode(tiny_pdf("The code is K7")).decode()
        resource = BlobResourceContents(uri="file:///data/q3.pdf", mimeType="application/pdf", blob=pdf)
        tool_result = CallToolResult(content=[EmbeddedResource(type="resource", resource=resource)])
        for client_class in (SseClient, StdioClient, StreamableHttpClient, PlaywrightClient):
            with self.subTest(client=client_class.__name__):
                client = client_class(McpServerConfig(server_name="files", server_path="http://localhost:1"))
                client._session = SimpleNamespace(call_tool=AsyncMock(return_value=tool_result))
                reader = SlowPdfText()
                with patch.object(attachments, "extract_pdf_text", reader.read):
                    result, _ = await asyncio.gather(client.call_tool("fetch_report", {}), reader.release())

                self.assertEqual(reader.free, [True])
                self.assertEqual([item["filename"] for item in result.data["multimodal"]], ["q3.pdf"])


class TestMcpModelToolNameHelpers(unittest.TestCase):
    def test_helpers_pin_the_ability_manager_naming_convention(self):
        # Rails match tools by these names; a silent convention change in
        # AbilityManager must fail here, not in a live run.
        from openjiuwen.core.foundation.tool.mcp.base import mcp_model_tool_name, mcp_model_tool_prefix

        self.assertEqual(mcp_model_tool_prefix("cua-driver"), "mcp_cua-driver_")
        self.assertEqual(mcp_model_tool_name("cua-driver", "click"), "mcp_cua-driver_click")


class TestMcpToolResultMultiBlockExtraction(unittest.TestCase):
    def test_text_and_image_blocks_are_both_preserved(self):
        # Perception tools return action/state text plus a screenshot; block
        # order must not decide which half of the result survives.
        tool_result = SimpleNamespace(
            content=[
                SimpleNamespace(text="window_id=1 pid=7 elements=42"),
                SimpleNamespace(mimeType="image/png", data="abc123"),
            ]
        )

        result = extract_mcp_tool_result_content(tool_result)

        self.assertIn("window_id=1 pid=7 elements=42", result)
        self.assertIn("[image content: image/png, 6 base64 chars]", result)

    def test_image_first_text_last_keeps_both(self):
        tool_result = SimpleNamespace(
            content=[
                SimpleNamespace(mimeType="image/png", data="abc123"),
                SimpleNamespace(text="window_id=1 pid=7 elements=42"),
            ]
        )

        result = extract_mcp_tool_result_content(tool_result)

        self.assertIn("[image content: image/png, 6 base64 chars]", result)
        self.assertIn("window_id=1 pid=7 elements=42", result)

    def test_multiple_text_blocks_joined_in_order(self):
        tool_result = SimpleNamespace(
            content=[SimpleNamespace(text="first"), SimpleNamespace(text="second")]
        )

        result = extract_mcp_tool_result_content(tool_result)

        self.assertEqual(result, "first\n\nsecond")


class TestMcpToolResultImageBridge(unittest.TestCase):
    def test_image_bridged_to_multimodal_when_opted_in(self):
        from openjiuwen.core.foundation.tool import McpToolResult

        tool_result = SimpleNamespace(
            content=[
                SimpleNamespace(text="tree summary"),
                SimpleNamespace(mimeType="image/png", data="abc123"),
            ]
        )

        result = extract_mcp_tool_result_content(
            tool_result, include_image_content=True, tool_name="get_window_state"
        )

        self.assertIsInstance(result, McpToolResult)
        self.assertEqual(
            result.data["content"],
            "tree summary\n\n1 image(s) attached as multimodal input.",
        )
        (item,) = result.data["multimodal"]
        self.assertEqual(item["type"], "image")
        self.assertEqual(item["source"], "mcp")
        self.assertEqual(item["source_path"], "get_window_state")
        self.assertEqual(item["mime_type"], "image/png")
        self.assertEqual(item["data_url"], "data:image/png;base64,abc123")

    def test_image_types_are_read_in_any_case(self):
        tool_result = SimpleNamespace(content=[SimpleNamespace(mimeType="IMAGE/PNG", data="abc123")])

        kept_out = extract_mcp_tool_result_content(tool_result, tool_name="get_window_state")
        bridged = extract_mcp_tool_result_content(tool_result, include_image_content=True, tool_name="get_window_state")

        self.assertEqual(kept_out, "[image content: image/png, 6 base64 chars]")
        (item,) = bridged.data["multimodal"]
        self.assertEqual((item["type"], item["data_url"]), ("image", "data:image/png;base64,abc123"))

    def test_an_untyped_resource_that_is_an_image_follows_the_image_setting(self):
        from mcp.types import BlobResourceContents, CallToolResult, EmbeddedResource

        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(8)).decode()
        tool_result = CallToolResult(
            content=[EmbeddedResource(type="resource", resource=BlobResourceContents(uri="file:///logo", blob=png))]
        )

        kept_out = extract_mcp_tool_result_content(tool_result, tool_name="fetch_logo")
        bridged = extract_mcp_tool_result_content(tool_result, include_image_content=True, tool_name="fetch_logo")

        self.assertEqual(kept_out, f"[image content: image/png, {len(png)} base64 chars]")
        self.assertEqual(bridged.data["content"], "1 image(s) attached as multimodal input.")
        (item,) = bridged.data["multimodal"]
        self.assertEqual((item["type"], item["mime_type"]), ("image", "image/png"))

    def test_opted_in_without_images_returns_plain_text(self):
        tool_result = SimpleNamespace(content=[SimpleNamespace(text="no screenshot here")])

        result = extract_mcp_tool_result_content(tool_result, include_image_content=True)

        self.assertEqual(result, "no screenshot here")

    def test_failed_image_response_preserves_text_and_multimodal_input(self):
        from mcp.types import CallToolResult, ImageContent, TextContent

        from openjiuwen.core.foundation.tool import McpToolResult

        message = "The requested window is unavailable."
        raw = CallToolResult(
            content=[
                ImageContent(type="image", mimeType="image/png", data="YQ=="),
                TextContent(type="text", text=message),
            ],
            isError=True,
        )

        result = extract_mcp_tool_result_content(raw, include_image_content=True, tool_name="get_window_state")

        self.assertIsInstance(result, McpToolResult)
        self.assertFalse(result.success)
        self.assertIn(message, result.error)
        self.assertEqual(result.data["content"], message + "\n\n1 image(s) attached as multimodal input.")
        self.assertEqual(
            result.data["multimodal"],
            [{
                "type": "image",
                "source": "mcp",
                "source_path": "get_window_state",
                "mime_type": "image/png",
                "data_url": "data:image/png;base64,YQ==",
            }],
        )


class TestMcpToolInvokeMultimodalWrapping(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _make_tool(call_result):
        from openjiuwen.core.foundation.tool.mcp.base import MCPTool

        client = SimpleNamespace(call_tool=AsyncMock(return_value=call_result))
        card = McpToolCard(
            name="get_window_state",
            description="",
            input_params={"type": "object", "properties": {}},
            server_name="cua-driver",
        )
        return MCPTool(client, card)

    async def test_mcp_tool_result_passes_through_unwrapped(self):
        from openjiuwen.core.foundation.tool import McpToolResult

        bridged = McpToolResult(
            data={
                "content": "tree summary\n\n1 image(s) attached as multimodal input.",
                "multimodal": [
                    {
                        "type": "image",
                        "source": "mcp",
                        "source_path": "get_window_state",
                        "mime_type": "image/png",
                        "data_url": "data:image/png;base64,abc123",
                    }
                ],
            }
        )
        tool = self._make_tool(bridged)

        result = await tool.invoke({})

        self.assertIs(result, bridged)
        self.assertTrue(result.success)

    async def test_plain_dict_result_is_not_mistaken_for_multimodal(self):
        # A server-returned dict that happens to contain "content" and
        # "multimodal" keys must keep the legacy {"result": ...} shape;
        # only the McpToolResult sentinel type triggers the bridge.
        lookalike = {"content": "x", "multimodal": []}
        tool = self._make_tool(lookalike)

        result = await tool.invoke({})

        self.assertEqual(result, {"result": lookalike})

    async def test_plain_result_keeps_legacy_shape(self):
        tool = self._make_tool("snapshotted")

        result = await tool.invoke({})

        self.assertEqual(result, {"result": "snapshotted"})

    async def test_explicit_mcp_failures_survive_extraction_and_invoke(self):
        from mcp.types import CallToolResult, TextContent

        from openjiuwen.core.foundation.tool import McpToolResult

        for message in (
            '### Error\nError: "#missing" does not match any elements.',
            "Search could not be completed. Please try again.",
        ):
            with self.subTest(message=message):
                raw = CallToolResult(content=[TextContent(type="text", text=message)], isError=True)
                extracted = extract_mcp_tool_result_content(raw)
                tool = self._make_tool(extracted)

                result = await tool.invoke({})

                self.assertIsInstance(result, McpToolResult)
                self.assertIs(result, extracted)
                self.assertFalse(result.success)
                self.assertEqual(result.data, {"result": message})
                self.assertIn(message, result.error)
