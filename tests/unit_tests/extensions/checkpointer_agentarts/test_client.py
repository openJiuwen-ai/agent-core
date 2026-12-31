# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Verify HTTP exception translation without opening a network connection."""

from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.extensions.checkpointer.agentarts.client import AgentArtsApiError, AgentArtsMemoryClient


@pytest.mark.asyncio
async def test_response_error_preserves_framework_and_python_causes(monkeypatch):
    client = AgentArtsMemoryClient(base_url="https://example.invalid", space_id="space", api_key="test")
    http = Mock()
    error = aiohttp.ClientResponseError(Mock(real_url="https://example.invalid"), (), status=503)
    http.request.side_effect = error
    monkeypatch.setattr(client, "_http", AsyncMock(return_value=http))

    with pytest.raises(AgentArtsApiError) as caught:
        await client.get_session("s1")

    assert caught.value.status is StatusCode.ERROR  # framework generic code
    assert caught.value.http_status == 503
    assert caught.value.cause is caught.value.__cause__ is error
