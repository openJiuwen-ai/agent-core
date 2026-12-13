# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import json

import pytest
from pydantic import ValidationError

from openjiuwen.core.foundation.llm.model_clients.openai_model_client import _parse_gateway_stream_line
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall


def _gateway_line(arguments):
    payload = {
        "choices": [{
            "delta": {
                "tool_calls": [{
                    "index": 0,
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "bash", "arguments": arguments},
                }]
            }
        }]
    }
    return "data: " + json.dumps(payload)


def test_arguments_dict_is_normalized_to_json_string():
    call = ToolCall(id="1", type="function", name="bash", arguments={"command": "pwd"})

    assert isinstance(call.arguments, str)
    assert json.loads(call.arguments) == {"command": "pwd"}


def test_arguments_list_is_normalized_to_json_string():
    call = ToolCall(id="1", type="function", name="bash", arguments=[{"command": "pwd"}])

    assert isinstance(call.arguments, str)
    assert json.loads(call.arguments) == [{"command": "pwd"}]


def test_arguments_string_is_unchanged():
    raw = '{"command": "pwd"}'

    call = ToolCall(id="1", type="function", name="bash", arguments=raw)

    assert call.arguments == raw


def test_unsupported_arguments_type_still_fails():
    with pytest.raises(ValidationError):
        ToolCall(id="1", type="function", name="bash", arguments=123)


def test_gateway_stream_dict_arguments_normalized():
    chunk = _parse_gateway_stream_line(_gateway_line({"command": "pwd"}))

    assert chunk is not None
    assert isinstance(chunk.tool_calls[0].arguments, str)
    assert json.loads(chunk.tool_calls[0].arguments) == {"command": "pwd"}


def test_gateway_stream_list_arguments_normalized():
    chunk = _parse_gateway_stream_line(_gateway_line([{"command": "pwd"}]))

    assert chunk is not None
    assert json.loads(chunk.tool_calls[0].arguments) == [{"command": "pwd"}]


def test_gateway_stream_string_arguments_unchanged():
    raw = '{"command": "pwd"}'

    chunk = _parse_gateway_stream_line(_gateway_line(raw))

    assert chunk is not None
    assert chunk.tool_calls[0].arguments == raw
