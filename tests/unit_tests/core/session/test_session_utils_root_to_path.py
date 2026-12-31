# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for session.utils.root_to_path edge cases."""

from openjiuwen.core.session.utils import (
    expand_nested_structure,
    get_value_by_nested_path,
    root_to_path,
    update_dict,
)


def test_root_to_path_out_of_bounds_negative_intermediate_index_returns_none():
    """Out-of-bounds negative intermediate list indices must return (None, None) instead of raising IndexError."""
    data = {"a": [{"b": 1}]}
    assert root_to_path("a[-5].b", data) == (None, None)
    assert get_value_by_nested_path("a[-5].b", data) is None
    assert get_value_by_nested_path("a[-1].b", data) == 1


def test_root_to_path_creates_nested_containers_inside_lists():
    """create_if_absent=True must initialize nested dict/list slots inside lists instead of leaving None."""
    target = {}
    update_dict({"a[0].b": 1, "m[0][1]": 2}, target)
    assert target == {"a": [{"b": 1}], "m": [[None, 2]]}

    expanded = expand_nested_structure({"items[1].name": "widget"})
    assert expanded == {"items": [None, {"name": "widget"}]}

def test_write_helpers_skip_out_of_bounds_negative_list_paths():
    from openjiuwen.core.session.utils import expand_nested_structure, update_dict

    source = {"items": [1]}
    update_dict({"items[-3]": 2, "name": "valid"}, source)
    assert source == {"items": [1], "name": "valid"}

    expanded = expand_nested_structure({"items[0]": 1, "items[-3].name": "invalid", "name": "valid"})
    assert expanded == {"items": [1], "name": "valid"}
