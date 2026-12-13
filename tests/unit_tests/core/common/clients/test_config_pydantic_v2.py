# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import subprocess
import sys

import aiohttp
import pytest
from pydantic import ValidationError

from openjiuwen.core.common.clients.connector_pool import ConnectorPoolConfig
from openjiuwen.core.common.clients.http_client import SessionConfig


@pytest.mark.parametrize(
    "module",
    [
        "openjiuwen.core.common.clients.connector_pool",
        "openjiuwen.core.common.clients.http_client",
    ],
)
def test_import_emits_no_pydantic_v1_config_deprecation(module):
    code = (
        "import warnings\n"
        "from pydantic import PydanticDeprecatedSince20\n"
        "warnings.simplefilter('error', PydanticDeprecatedSince20)\n"
        f"import {module}\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_connector_pool_config_keeps_frozen_and_extra_forbid():
    assert ConnectorPoolConfig.model_config.get("frozen") is True
    assert ConnectorPoolConfig.model_config.get("extra") == "forbid"
    config = ConnectorPoolConfig()
    with pytest.raises(ValidationError):
        config.limit = 5
    with pytest.raises(ValidationError):
        ConnectorPoolConfig(unknown_field=1)


def test_session_config_keeps_arbitrary_types_and_extra_forbid():
    assert SessionConfig.model_config.get("arbitrary_types_allowed") is True
    assert SessionConfig.model_config.get("extra") == "forbid"
    auth = aiohttp.BasicAuth("user", "pass")
    assert SessionConfig(auth=auth).auth is auth
    with pytest.raises(ValidationError):
        SessionConfig(unknown_field=1)
