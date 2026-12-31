# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""JSON body templates should preserve booleans, nulls and quoted text."""

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from openjiuwen.core.workflow import (
    HttpComponentConfig,
    HttpRequestBodyConfig,
    HTTPRequestComponent,
    HttpRequestParamConfig,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "template",
    [
        '{"name":"{{name}}","flags":[true,false,null],"label":"true false null"}',
        "{'name':'{{name}}','flags':[True,False,None],'label':'true false null'}",
    ],
)
async def test_http_json_body_preserves_literal_types(template):
    received = []

    async def receive(request):
        if request.content_type != "application/json":
            return web.Response(status=400)
        received.append(await request.json())
        return web.Response(status=200)

    app = web.Application()
    app.router.add_post("/", receive)
    async with TestServer(app) as server:
        params = HttpRequestParamConfig(
            url=str(server.make_url("/")),
            method="POST",
            body=HttpRequestBodyConfig(json_data=template),
        )
        component = HTTPRequestComponent(config=HttpComponentConfig(request_params=params))
        result = await component.executable.invoke({"name": "sample"}, None, None)

    assert result["statusCode"] == 200
    assert received == [{"name": "sample", "flags": [True, False, None], "label": "true false null"}]
