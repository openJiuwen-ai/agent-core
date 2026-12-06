# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Runtime enum validation for arguments passed to local tools."""

from typing import Literal
from unittest.mock import Mock

import pytest
from pydantic import BaseModel

from openjiuwen.core.common.exception.errors import ValidationError
from openjiuwen.core.common.utils.schema_utils import SchemaUtils
from openjiuwen.core.foundation.tool import LocalFunction, ToolCard, tool


pytestmark = [pytest.mark.asyncio, pytest.mark.level0]

COLOR = {"type": "string", "enum": ["red", "green"]}
NUMBER = {"type": "integer", "enum": [1, 2]}


def _card(field_schema: dict) -> ToolCard:
    return ToolCard(name="record", input_params={
        "type": "object",
        "properties": {"value": field_schema},
        "required": ["value"],
    })


@pytest.mark.parametrize(("field_schema", "value"), [
    pytest.param(COLOR, "blue", id="string"),
    pytest.param(NUMBER, 3, id="integer"),
    pytest.param(NUMBER, "3", id="coerced-integer"),
])
async def test_invoke_rejects_invalid_enum_before_call(field_schema, value):
    record = Mock()
    local_tool = LocalFunction(_card(field_schema), record)

    with pytest.raises(ValidationError):
        await local_tool.invoke({"value": value})
    record.assert_not_called()


@pytest.mark.parametrize(("field_schema", "value", "expected"), [
    pytest.param(COLOR, "red", "red", id="string"),
    pytest.param(NUMBER, "1", 1, id="coerced-integer"),
])
async def test_invoke_passes_valid_enum_to_function(field_schema, value, expected):
    record = Mock(side_effect=lambda value: value)
    local_tool = LocalFunction(_card(field_schema), record)

    assert await local_tool.invoke({"value": value}) == expected
    record.assert_called_once_with(value=expected)


async def test_stream_rejects_invalid_enum_before_first_item():
    calls = []

    def stream_value(value):
        calls.append(value)
        yield value

    local_tool = LocalFunction(_card(COLOR), stream_value)
    with pytest.raises(ValidationError):
        await anext(local_tool.stream({"value": "blue"}))
    assert calls == []


async def test_decorated_tool_enforces_literal_at_invocation():
    calls = []

    @tool
    def record(value: Literal["red", "green"]) -> str:
        calls.append(value)
        return value

    with pytest.raises(ValidationError):
        await record.invoke({"value": "blue"})
    assert calls == []


async def test_enum_coercion_preserves_defaults_and_omitted_optional_fields():
    card = ToolCard(name="record", input_params={
        "type": "object",
        "properties": {
            "value": NUMBER,
            "color": {**COLOR, "default": "green"},
            "label": {"type": "string"},
        },
        "required": ["value", "color"],
    })
    record = Mock()
    await LocalFunction(card, record).invoke({"value": "1"})
    record.assert_called_once_with(value=1, color="green", label=None)


async def test_pydantic_literal_rejects_invalid_enum_before_call():
    class Input(BaseModel):
        value: Literal["red", "green"]

    record = Mock()
    local_tool = LocalFunction(ToolCard(name="record", input_params=Input), record)

    with pytest.raises(ValidationError):
        await local_tool.invoke({"value": "blue"})
    record.assert_not_called()


async def test_optional_literal_tool_accepts_omission_and_explicit_none():
    calls = []

    @tool
    def record(value: Literal["red", "green"] | None = None):
        calls.append(value)

    await record.invoke({})
    await record.invoke({"value": None})
    with pytest.raises(ValidationError):
        await record.invoke({"value": "blue"})
    assert calls == [None, None]


async def test_omittable_non_nullable_enum_rejects_explicit_none():
    card = ToolCard(name="record", input_params={"type": "object", "properties": {"value": COLOR}})
    record = Mock()
    local_tool = LocalFunction(card, record)

    await local_tool.invoke({})
    with pytest.raises(ValidationError):
        await local_tool.invoke({"value": None})
    record.assert_called_once_with(value=None)


async def test_required_nullable_literal_accepts_none_but_requires_the_argument():
    calls = []

    @tool
    def record(value: Literal["red", "green"] | None):
        calls.append(value)

    with pytest.raises(ValidationError):
        await record.invoke({})
    await record.invoke({"value": None})
    assert calls == [None]


async def test_nested_nullable_literal_allows_null_items():
    calls = []

    @tool
    def record(values: list[Literal["red", "green"] | None]):
        calls.append(values)

    await record.invoke({"values": [None, "red"]})
    with pytest.raises(ValidationError):
        await record.invoke({"values": ["blue"]})
    assert calls == [[None, "red"]]


class _SingleLiteralArgs(BaseModel):
    color: Literal["red"]
    count: Literal[2]


async def test_pydantic_single_literal_schema_preserves_constants_and_coercion():
    schema = _SingleLiteralArgs.model_json_schema()
    local_schema = SchemaUtils.get_schema_dict(SchemaUtils.get_schema_class(schema))
    record = Mock()
    await LocalFunction(ToolCard(name="record", input_params=schema), record).invoke({"color": "red", "count": "2"})

    record.assert_called_once_with(color="red", count=2)
    assert local_schema["properties"]["color"]["const"] == "red"
    assert local_schema["properties"]["count"]["const"] == 2


@pytest.mark.parametrize(("color", "count"), [("blue", 2), ("red", "3")])
async def test_pydantic_single_literal_schema_rejects_invalid_constants(color, count):
    record = Mock()
    local_tool = LocalFunction(ToolCard(name="record", input_params=_SingleLiteralArgs.model_json_schema()), record)

    with pytest.raises(ValidationError):
        await local_tool.invoke({"color": color, "count": count})
    record.assert_not_called()


async def test_decorated_tool_rejects_nested_pydantic_constant():
    calls = []

    @tool
    def record(options: _SingleLiteralArgs):
        calls.append(options)

    await record.invoke({"options": {"color": "red", "count": 2}})
    with pytest.raises(ValidationError):
        await record.invoke({"options": {"color": "blue", "count": 2}})
    assert calls == [{"color": "red", "count": 2}]
