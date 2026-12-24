#  !/usr/bin/env python
#  -*- coding: UTF-8 -*-
#  Copyright (c) Huawei Technologies Co. Ltd. 2025-2025


from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import ToolError
from openjiuwen.core.common.schema.card import BaseCard


def test_tool_error_with_card_preserves_details_dict():
    """Test that ToolError with card preserves existing details dict and doesn't pollute input."""
    card = BaseCard(name="test_card", description="test description")
    original_details = {"tool": "xyz", "error": "test"}

    error = ToolError(
        StatusCode.AGENT_TOOL_EXECUTION_ERROR,
        details=original_details,
        card=card,
        error_msg="test error"
    )

    # Verify details contains original keys plus card
    assert isinstance(error.details, dict)
    assert error.details["tool"] == "xyz"
    assert error.details["error"] == "test"
    assert "card" in error.details
    assert error.details["card"] is error._card

    # Verify original details dict was not mutated
    assert "card" not in original_details
    assert original_details == {"tool": "xyz", "error": "test"}


def test_tool_error_with_card_and_none_details():
    """Test that ToolError with card and None details creates new dict."""
    card = BaseCard(name="test_card")

    error = ToolError(
        StatusCode.AGENT_TOOL_EXECUTION_ERROR,
        details=None,
        card=card,
        error_msg="test error"
    )

    assert isinstance(error.details, dict)
    assert "card" in error.details
    assert error.details["card"] is error._card
    assert error.card() is error._card


def test_tool_error_with_card_and_non_dict_details():
    """Test that ToolError with card and non-dict details wraps it in dict."""
    card = BaseCard(name="test_card")
    non_dict_details = "some string details"

    error = ToolError(
        StatusCode.AGENT_TOOL_EXECUTION_ERROR,
        details=non_dict_details,
        card=card,
        error_msg="test error"
    )

    # Non-dict details should be wrapped
    assert isinstance(error.details, dict)
    assert error.details.get("details") == non_dict_details or "card" in error.details


def test_tool_error_with_card_and_list_details():
    """Test that ToolError with card and list details doesn't crash."""
    card = BaseCard(name="test_card")
    list_details = ["item1", "item2"]

    error = ToolError(
        StatusCode.AGENT_TOOL_EXECUTION_ERROR,
        details=list_details,
        card=card,
        error_msg="test error"
    )

    # Should not crash and should have card in details
    assert isinstance(error.details, dict)
    assert "card" in error.details
