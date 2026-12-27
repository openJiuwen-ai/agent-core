#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Regression tests for GitCode #2715 / GitHub #3748: empty tool arguments mean zero-arg call."""

import pytest

from openjiuwen.core.single_agent.ability_manager import AbilityManager


@pytest.mark.parametrize("arguments", ["", "   ", "\n\t", "{}"])
def test_empty_tool_arguments_parse_as_empty_dict(arguments):
    """OpenAI-compatible providers emit empty/whitespace arguments for zero-arg calls."""
    assert AbilityManager._parse_tool_arguments(arguments) == {}
    assert AbilityManager._parse_tool_arguments_with_repair(arguments) == ({}, None)


@pytest.mark.parametrize(
    "arguments,expected",
    [('{"x": 1}', {"x": 1}), ("[1, 2]", [1, 2]), (0, 0)],
)
def test_non_empty_tool_arguments_unchanged(arguments, expected):
    assert AbilityManager._parse_tool_arguments(arguments) == expected


@pytest.mark.parametrize("arguments", ["{bad", '{"x":'])
def test_malformed_tool_arguments_still_raise(arguments):
    with pytest.raises(ValueError, match="Invalid tool arguments JSON"):
        AbilityManager._parse_tool_arguments(arguments)


def test_none_arguments_passthrough():
    """Non-str arguments (including None) bypass JSON parsing unchanged."""
    assert AbilityManager._parse_tool_arguments_with_repair(None) == (None, None)
