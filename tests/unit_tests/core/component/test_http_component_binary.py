# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All rights reserved.
"""Explicit binary responses must preserve the bytes received over HTTP."""

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from openjiuwen.core.workflow import (
    HttpComponentConfig,
    HTTPRequestComponent,
    HttpRequestParamConfig,
    HttpResponseFormat,
    HttpResponseHandlingConfig,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type, payload",
    [
        ("text/plain", b"\xff\xfe\x00"),
        ("application/json", b'{"value": 1}'),
    ],
)
async def test_binary_response_preserves_bytes_for_text_content_types(content_type, payload):
    async def respond(request):
        return web.Response(body=payload, content_type=content_type)

    app = web.Application()
    app.router.add_get("/", respond)
    async with TestServer(app) as server:
        params = HttpRequestParamConfig(
            url=str(server.make_url("/")),
            response_handling=HttpResponseHandlingConfig(response_format=HttpResponseFormat.BINARY),
        )
        component = HTTPRequestComponent(config=HttpComponentConfig(request_params=params))
        result = await component.executable.invoke({}, None, None)

    assert result["ok"] is True
    assert isinstance(result["body"], bytes)
    assert result["body"] == payload
