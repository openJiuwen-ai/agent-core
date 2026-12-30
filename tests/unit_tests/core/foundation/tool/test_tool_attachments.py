# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for the helpers tools use to hand images to the model."""

from __future__ import annotations

import base64

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.tool import make_tool_image, tool_output_with_attachments
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent

# A 1x1 PNG.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGD4DwABBAEAwS2OUAAAAABJRU5ErkJggg=="
)
_PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(_PNG).decode()


@pytest.mark.parametrize(
    "image",
    [_PNG, base64.b64encode(_PNG).decode(), _PNG_DATA_URL],
    ids=["bytes", "base64", "data_url"],
)
def test_make_tool_image_builds_the_item_the_agent_reads(image):
    item = make_tool_image(image, source="chart", source_path="sales.png", keep_in_context=False)
    output = tool_output_with_attachments("Chart drawn.", [item], rows=12)

    assert item == {
        "type": "image",
        "source": "chart",
        "source_path": "sales.png",
        "mime_type": "image/png",
        "data_url": _PNG_DATA_URL,
        "keep_in_context": False,
    }
    assert output.success is True
    assert output.data == {"content": "Chart drawn.", "rows": 12, "multimodal": [item]}
    assert ReActAgent._iter_multimodal_image_items(output) == [item]


@pytest.mark.parametrize(
    "image",
    [base64.encodebytes(_PNG).decode(), _PNG_DATA_URL[:40] + "\n" + _PNG_DATA_URL[40:] + "\n"],
    ids=["base64_lines", "data_url_lines"],
)
def test_make_tool_image_removes_line_breaks(image):
    assert "\n" in image.strip(), "a line break inside the text"
    assert make_tool_image(image)["data_url"] == _PNG_DATA_URL


def test_images_given_as_a_multimodal_field_are_refused():
    item = {"type": "image", "data_url": "not checked"}

    with pytest.raises(BaseError, match="attachments"):
        tool_output_with_attachments("Chart drawn.", [], multimodal=[item])
