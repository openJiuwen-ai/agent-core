# coding: utf-8
"""Fixed-length tuple annotations keep per-position types in tool schemas."""

import pytest
from jsonschema import Draft202012Validator

from openjiuwen.core.common.exception.errors import ValidationError
from openjiuwen.core.foundation.tool import tool


@pytest.mark.asyncio
async def test_fixed_tuple_schema_uses_prefix_items_and_rejects_wrong_order():
    @tool
    def reserve(item: tuple[str, int]):
        """Reserve an item."""
        return item

    prop = reserve.card.input_params["properties"]["item"]
    Draft202012Validator.check_schema(prop)
    assert prop["prefixItems"] == [{"type": "string"}, {"type": "integer"}]
    assert prop["minItems"] == 2
    assert prop["maxItems"] == 2

    validator = Draft202012Validator(reserve.card.input_params)
    valid = {"item": ["A7", 2]}
    assert validator.is_valid(valid)
    assert await reserve.invoke(valid) == ["A7", 2]

    for item in (["A7"], ["A7", 2, 3]):
        assert not validator.is_valid({"item": item})


@pytest.mark.asyncio
@pytest.mark.parametrize("item", [[2, "A7"], ["A7", "B8"], [1, 2]])
async def test_fixed_tuple_invoke_rejects_wrong_position_types(item):
    @tool
    def reserve(payload: tuple[str, int]):
        """Reserve an item."""
        return payload

    with pytest.raises(ValidationError):
        await reserve.invoke({"payload": item})


@pytest.mark.asyncio
async def test_optional_fixed_tuple_allows_explicit_none():
    from typing import Optional

    @tool
    def maybe(payload: Optional[tuple[str, int]] = None):
        """Optional tuple payload."""
        return payload

    prop = maybe.card.input_params["properties"]["payload"]
    assert prop.get("nullable") is True
    assert await maybe.invoke({"payload": None}) is None
    assert await maybe.invoke({"payload": ["A7", 2]}) == ["A7", 2]
    with pytest.raises(ValidationError):
        await maybe.invoke({"payload": [2, "A7"]})


def test_variadic_tuple_schema_keeps_single_item_type():
    @tool
    def sum_numbers(values: tuple[int, ...]):
        """Sum numbers."""
        return sum(values)

    prop = sum_numbers.card.input_params["properties"]["values"]
    assert prop == {"type": "array", "items": {"type": "integer"}, "description": "values"}
