# SPDX-License-Identifier: Apache-2.0

import asyncio
from typing import Literal, get_args

import pytest
from jsonschema import Draft202012Validator

from openjiuwen.core.foundation.tool import tool
from openjiuwen.core.foundation.tool.utils.callable_schema_extractor import CallableSchemaExtractor


# 同一组混合类型字面量的两种声明顺序，结果不应随首值变化。
MIXED_LITERALS = [
    Literal["auto", 1, 2],
    Literal[1, 2, "auto"],
]


@pytest.mark.parametrize("literal_type", MIXED_LITERALS)
def test_mixed_literal_schema_accepts_declared_values(literal_type: object) -> None:
    schema = CallableSchemaExtractor.get_type_schema(literal_type)
    # Mixed-type literals emit a ``type`` array (not a single scalar type) so
    # the pydantic fallback in SchemaUtils builds a Union instead of Any.
    assert isinstance(schema.get("type"), list)
    assert schema["enum"] == list(get_args(literal_type))

    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    for value in get_args(literal_type):
        assert validator.is_valid(value)
    assert not validator.is_valid("manual")
    assert not validator.is_valid(3)
    assert not validator.is_valid({"unexpected": 1})


@pytest.mark.parametrize("literal_type", MIXED_LITERALS)
def test_tool_card_mixed_literal_keeps_declared_values(literal_type: object) -> None:
    def choose(mode: literal_type):
        return mode

    # 从公开装饰器入口观察最终工具卡片和实际调用值，避免只验证内部生成器。
    decorated = tool(choose)
    validator = Draft202012Validator(decorated.card.input_params)
    for value in get_args(literal_type):
        assert validator.is_valid({"mode": value})
        result = asyncio.run(decorated.invoke({"mode": value}))
        assert result == value
        assert type(result) is type(value)
    assert not validator.is_valid({"mode": 3})
    assert not validator.is_valid({"mode": "manual"})
    assert not validator.is_valid({})


@pytest.mark.parametrize("literal_type", MIXED_LITERALS)
def test_tool_invoke_rejects_invalid_enum_value(literal_type: object) -> None:
    """Invalid enum values must be rejected by invoke, not silently accepted."""

    def choose(mode: literal_type):
        return mode

    decorated = tool(choose)
    with pytest.raises(Exception):
        asyncio.run(decorated.invoke({"mode": 3}))
    with pytest.raises(Exception):
        asyncio.run(decorated.invoke({"mode": "manual"}))


@pytest.mark.parametrize(("literal_type", "expected_type"), [
    (Literal["text", "bytes"], "string"),
    (Literal[1, 2], "integer"),
    (Literal[1.5, 2.5], "number"),
    (Literal[1, 2.5], "number"),
    (Literal[True, False], "boolean"),
    (Literal[None], "null"),
    (Literal["auto", None], ["string", "null"]),
])
def test_literal_schema_keeps_single_type_and_accepts_declared_values(
        literal_type: object, expected_type: str | None) -> None:
    schema = CallableSchemaExtractor.get_type_schema(literal_type)
    assert schema.get("type") == expected_type
    assert schema["enum"] == list(get_args(literal_type))

    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    for value in get_args(literal_type):
        assert validator.is_valid(value)
