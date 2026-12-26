#  !/usr/bin/env python
#  -*- coding: UTF-8 -*-
#  Copyright c) Huawei Technologies Co. Ltd. 2025-2025

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import (
    build_error,
    raise_error,
    STATUS_TO_EXCEPTION,
    _format_template,
    BaseError,
    ToolError,
)
from openjiuwen.core.common.schema.card import BaseCard


def test_build_error_returns_instance():
    e = build_error(StatusCode.AGENT_TOOL_EXECUTION_ERROR, msg="failed", details={"tool": "xyz"})
    assert isinstance(e, BaseError)
    assert e.code == StatusCode.AGENT_TOOL_EXECUTION_ERROR.code
    assert e.details == {"tool": "xyz"}


def test_raise_error_raises_correct_type():
    expected = STATUS_TO_EXCEPTION[StatusCode.AGENT_TOOL_EXECUTION_ERROR]
    with pytest.raises(expected):
        raise_error(StatusCode.AGENT_TOOL_EXECUTION_ERROR, msg="fail")


def test_build_error_maps_to_manual_override():
    # Some legacy manual override keys may not exist in the current StatusCode enum.
    # Verify that building an error for an existing "tool not found" code returns the
    # expected exception class from the STATUS_TO_EXCEPTION map.
    key = StatusCode.AGENT_TOOL_NOT_FOUND if hasattr(StatusCode, "AGENT_TOOL_NOT_FOUND") \
        else StatusCode.AGENT_TOOL_NOT_FOUND
    exc_cls = STATUS_TO_EXCEPTION[key]
    e2 = build_error(key)
    assert isinstance(e2, exc_cls)


def test_format_template_missing_key_safe():
    # Use the current enum member name
    tmpl = StatusCode.WORKFLOW_EXECUTION_ERROR.errmsg
    rendered = _format_template(tmpl, params=None)
    assert isinstance(rendered, str)
    assert "<missing:" in rendered


def test_component_end_param_invalid_code_is_in_end_component_section():
    """End 组件错误码必须落在 End 组件段 101010-101019，不能占用 workflow 校验段"""

    status = StatusCode.COMPONENT_END_PARAM_INVALID
    assert status.code == 101010

    workflow_codes = {s.code for s in StatusCode if s.name.startswith("WORKFLOW_")}
    assert status.code not in workflow_codes


def _demo_card() -> BaseCard:
    return BaseCard(name="demo_tool", description="demo card for ToolError tests")


def test_tool_error_with_card_keeps_callers_details():
    card = _demo_card()
    details = {"tool": "demo_tool", "attempt": 1}

    error = ToolError(StatusCode.TOOL_CARD_INVALID, details=details, card=card)

    assert error.card() is not None
    assert error.details["tool"] == "demo_tool"
    assert error.details["attempt"] == 1
    assert error.details["card"] == error.card()
    # The caller's mapping must not be mutated by the exception itself.
    assert details == {"tool": "demo_tool", "attempt": 1}


def test_tool_error_with_card_and_without_details():
    error = ToolError(StatusCode.TOOL_CARD_INVALID, card=_demo_card())

    assert list(error.details.keys()) == ["card"]


def test_tool_error_with_card_and_non_mapping_details():
    error = ToolError(StatusCode.TOOL_CARD_INVALID, details="raw failure text", card=_demo_card())

    assert error.details["details"] == "raw failure text"
    assert error.details["card"] == error.card()


def test_tool_error_without_card_keeps_details_unchanged():
    details = {"tool": "demo_tool"}

    error = ToolError(StatusCode.TOOL_CARD_INVALID, details=details)

    assert error.card() is None
    assert error.details == {"tool": "demo_tool"}


def test_build_error_for_tool_execution_error_keeps_details():
    error = build_error(StatusCode.TOOL_EXECUTION_ERROR, details={"tool": "demo_tool"}, card=_demo_card())

    assert isinstance(error, ToolError)
    assert error.details["tool"] == "demo_tool"
    assert error.details["card"] == error.card()
