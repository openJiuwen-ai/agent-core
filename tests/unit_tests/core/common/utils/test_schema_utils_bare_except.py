# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests for #2766: remove_none_values must not swallow BaseException."""

import pytest

from openjiuwen.core.common.utils.schema_utils import SchemaUtils


class _BadStr:
    def __str__(self):
        raise ValueError("cannot stringify")


class _Interrupted:
    def __str__(self):
        raise KeyboardInterrupt


class _Exiting:
    def __str__(self):
        raise SystemExit(2)


def test_remove_none_values_returns_none_when_str_raises_exception():
    assert SchemaUtils.remove_none_values(_BadStr()) is None
    assert SchemaUtils.remove_none_values({"obj": _BadStr(), "keep": 1}) == {"keep": 1}


def test_remove_none_values_propagates_keyboard_interrupt():
    with pytest.raises(KeyboardInterrupt):
        SchemaUtils.remove_none_values(_Interrupted())


def test_remove_none_values_propagates_system_exit():
    with pytest.raises(SystemExit):
        SchemaUtils.remove_none_values(_Exiting())
