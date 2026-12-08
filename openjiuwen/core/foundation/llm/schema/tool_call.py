# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
from typing import Any, Optional

from pydantic import BaseModel


class ToolCall(BaseModel):
    """
    Tool Call
    Attributes:
        id: Tool call ID
        type: Tool call type
        name: Tool name
        arguments: Tool arguments — normally a JSON string; the workflow
            resume flow may temporarily hold a structured input object
            (e.g. InteractiveInput) that downstream parsing passes through
            as-is.
        index: Tool call index, used to distinguish multiple tool calls
        response_item_id: Optional provider response item ID for protocols
            that distinguish response item IDs from tool call IDs.
    """
    id: Optional[str]
    type: str
    name: str
    arguments: Any
    index: Optional[int] = None
    response_item_id: Optional[str] = None
