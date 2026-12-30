# SPDX-License-Identifier: Apache-2.0

"""Regression tests for Optional multi-branch unions in @tool schemas (GitCode #2997)."""

import pytest
from jsonschema import Draft202012Validator

from openjiuwen.core.foundation.tool import tool


@pytest.mark.asyncio
async def test_optional_union_tool_schema_accepts_all_branches():
    """``int | str | None`` must not collapse to ``{"type": "object"}``."""

    @tool
    def find_item(item_id: int | str | None = None):
        """Find an item by id."""
        return item_id

    prop = find_item.card.input_params["properties"]["item_id"]
    Draft202012Validator.check_schema(prop)
    assert prop["anyOf"] == [{"type": "integer"}, {"type": "string"}, {"type": "null"}]

    validator = Draft202012Validator(prop)
    for value in (7, "A7", None):
        assert validator.is_valid(value)
        assert await find_item.invoke({"item_id": value}) == value
    for invalid in (1.5, [1], {}):
        assert not validator.is_valid(invalid)


@pytest.mark.asyncio
async def test_typing_optional_union_accepts_all_branches():
    """``typing.Optional[Union[int, str]]`` produces the same anyOf schema."""
    from typing import Optional, Union

    @tool
    def find_item(item_id: Optional[Union[int, str]] = None):
        """Find an item by id."""
        return item_id

    prop = find_item.card.input_params["properties"]["item_id"]
    assert prop["anyOf"] == [{"type": "integer"}, {"type": "string"}, {"type": "null"}]
    for value in (7, "A7", None):
        assert await find_item.invoke({"item_id": value}) == value


def test_single_branch_optional_keeps_existing_nullable_schema():
    """``Optional[int]`` keeps the compact ``{"type": "integer", "nullable": True}``."""
    from typing import Optional

    @tool
    def find_item(item_id: Optional[int] = None):
        """Find an item by id."""
        return item_id

    prop = find_item.card.input_params["properties"]["item_id"]
    assert prop["type"] == "integer"
    assert prop["nullable"] is True
    assert "anyOf" not in prop
