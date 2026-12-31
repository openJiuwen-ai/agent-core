# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Check the multipart media type and body together on the wire."""

from io import BytesIO

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from openjiuwen.core.workflow import (
    HttpComponentConfig,
    HttpContentType,
    HttpRequestBodyConfig,
    HTTPRequestComponent,
    HttpRequestParamConfig,
    HttpRetryConfig,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [{"note": "hello"}, {"note": "hello", "upload": BytesIO(b"\x00\xff")}])
async def test_multipart_boundary_matches_body_on_each_attempt(fields):
    received = []

    async def receive(request):
        if request.content_type != "multipart/form-data" or "boundary=" not in request.headers["Content-Type"]:
            return web.Response(status=400)
        reader = await request.multipart()
        parts = {}
        async for part in reader:
            parts[part.name] = bytes(await part.read())
        received.append(parts)
        return web.Response(status=503 if len(received) == 1 else 200)

    app = web.Application()
    app.router.add_post("/", receive)
    async with TestServer(app) as server:
        params = HttpRequestParamConfig(
            url=str(server.make_url("/")),
            method="POST",
            body=HttpRequestBodyConfig(content_type=HttpContentType.MULTIPART_FORM, multipart_form=fields),
            retry_config=HttpRetryConfig(enabled=True, max_retries=1, retry_delay=1),
        )
        component = HTTPRequestComponent(config=HttpComponentConfig(request_params=params))
        result = await component.executable.invoke({}, None, None)

    expected = {
        key: value.getvalue() if isinstance(value, BytesIO) else value.encode() for key, value in fields.items()
    }
    assert result["statusCode"] == 200
    assert received == [expected, expected]
