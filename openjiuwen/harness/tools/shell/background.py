# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Background shell result with host-only ownership evidence."""

from pydantic import Field

from openjiuwen.core.foundation.tool.schema import ToolOutput


class BackgroundShellOutput(ToolOutput):
    """The receipt survives in-process delivery; normal shell output still contains only pid and status."""

    ownership_receipt: str | None = Field(default=None, exclude=True, repr=False)
