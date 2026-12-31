# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Windows stdio MCP children default to the ANSI code page (GBK); make StdioClient robust."""

import sys
import types
import unittest
from unittest.mock import patch

from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.core.foundation.tool.mcp.client.stdio_client import StdioClient


class _Transport:
    async def __aenter__(self):
        return "reader", "writer"

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _ConnectedSession:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def initialize(self):
        return None


def _capturing_mcp_modules(captured: dict):
    mcp = types.ModuleType("mcp")
    mcp.ClientSession = _ConnectedSession

    def _params(**kwargs):
        captured.update(kwargs)
        return types.SimpleNamespace(**kwargs)

    mcp.StdioServerParameters = _params
    client = types.ModuleType("mcp.client")
    stdio = types.ModuleType("mcp.client.stdio")
    stdio.stdio_client = lambda params: _Transport()
    client.stdio = stdio
    return {"mcp": mcp, "mcp.client": client, "mcp.client.stdio": stdio}


class TestStdioClientEncoding(unittest.IsolatedAsyncioTestCase):
    async def _connect_capture(self, params_overrides: dict, platform: str | None = None):
        config = McpServerConfig(
            server_name="demo",
            client_type="stdio",
            server_path="stdio://demo",
            params={"command": "python", "args": ["server.py"], **params_overrides},
        )
        client = StdioClient(config)
        captured: dict = {}
        patches = [patch.dict(sys.modules, _capturing_mcp_modules(captured))]
        if platform is not None:
            patches.append(patch.object(sys, "platform", platform))
        for p in patches:
            p.start()
        try:
            ok = await client.connect()
        finally:
            for p in reversed(patches):
                p.stop()
        return ok, captured

    async def test_windows_defaults_to_replace_and_injects_utf8_env(self):
        ok, captured = await self._connect_capture({}, platform="win32")
        self.assertTrue(ok)
        self.assertEqual(captured["encoding"], "utf-8")
        self.assertEqual(captured["encoding_error_handler"], "replace")
        self.assertEqual(captured["env"]["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(captured["env"]["PYTHONUTF8"], "1")

    async def test_windows_preserves_user_env_and_handler(self):
        ok, captured = await self._connect_capture(
            {
                "env": {"CUSTOM": "1", "PYTHONIOENCODING": "gbk"},
                "encoding_error_handler": "strict",
            },
            platform="win32",
        )
        self.assertTrue(ok)
        self.assertEqual(captured["encoding_error_handler"], "strict")
        self.assertEqual(captured["env"]["PYTHONIOENCODING"], "gbk")
        self.assertEqual(captured["env"]["PYTHONUTF8"], "1")
        self.assertEqual(captured["env"]["CUSTOM"], "1")

    async def test_posix_keeps_strict_and_env_untouched(self):
        ok, captured = await self._connect_capture({}, platform="linux")
        self.assertTrue(ok)
        self.assertEqual(captured["encoding_error_handler"], "strict")
        self.assertIsNone(captured["env"])

    async def test_encoding_passthrough_supports_legacy_codepage(self):
        ok, captured = await self._connect_capture({"encoding": "gbk"}, platform="win32")
        self.assertTrue(ok)
        self.assertEqual(captured["encoding"], "gbk")

    async def test_invalid_encoding_and_handler_fall_back(self):
        ok, captured = await self._connect_capture(
            {"encoding": "not-a-codec", "encoding_error_handler": "boom"},
            platform="win32",
        )
        self.assertTrue(ok)
        self.assertEqual(captured["encoding"], "utf-8")
        self.assertEqual(captured["encoding_error_handler"], "replace")

    async def test_windows_non_utf8_encoding_aligns_pythonioencoding(self):
        ok, captured = await self._connect_capture({"encoding": "gbk"}, platform="win32")
        self.assertTrue(ok)
        self.assertEqual(captured["encoding"], "gbk")
        self.assertEqual(captured["env"]["PYTHONIOENCODING"], "gbk")
        self.assertNotIn("PYTHONUTF8", captured["env"])

    async def test_non_string_encoding_and_handler_fall_back(self):
        ok, captured = await self._connect_capture(
            {"encoding": 123, "encoding_error_handler": ["strict"]}, platform="win32"
        )
        self.assertTrue(ok)
        self.assertEqual(captured["encoding"], "utf-8")
        self.assertEqual(captured["encoding_error_handler"], "replace")

    async def test_windows_accepts_mapping_env(self):
        from types import MappingProxyType

        ok, captured = await self._connect_capture(
            {"env": MappingProxyType({"CUSTOM": "1"})}, platform="win32"
        )
        self.assertTrue(ok)
        self.assertEqual(captured["env"]["CUSTOM"], "1")
        self.assertEqual(captured["env"]["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(captured["env"]["PYTHONUTF8"], "1")
