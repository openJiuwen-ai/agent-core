# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
from typing import Optional

from pydantic import BaseModel, Field, model_validator


class ToolCall(BaseModel):
    """
    Tool Call
    Attributes:
        id: Tool call ID
        type: Tool call type
        name: Tool name
        arguments: Tool arguments
        index: Tool call index, used to distinguish multiple tool calls
        response_item_id: Optional provider response item ID for protocols
            that distinguish response item IDs from tool call IDs.
        provider_index: Index the provider sent for this call. ``None`` means
            the provider did not send one. Kept separate from ``index`` because
            streaming merges may need to renumber ``index`` when a provider
            reuses the same value for different calls.
    """
    id: Optional[str]
    type: str
    name: str
    arguments: str
    index: Optional[int] = None
    response_item_id: Optional[str] = None
    provider_index: Optional[int] = Field(default=None, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _default_provider_index(cls, data: object) -> object:
        """Treat an explicitly built ``index`` as the provider's index.

        Callers that predate ``provider_index`` only pass ``index``. Streaming
        merge code passes ``provider_index`` explicitly (including ``None``)
        when the provider's value differs from the renumbered ``index``.
        """
        if isinstance(data, dict) and "provider_index" not in data:
            index = data.get("index")
            if index is not None:
                data = dict(data)
                data["provider_index"] = index
        return data
