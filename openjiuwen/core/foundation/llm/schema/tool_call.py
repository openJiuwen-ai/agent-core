# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import json
from typing import Optional

from pydantic import BaseModel, field_validator

from openjiuwen.core.foundation.llm.utf8_sanitize import sanitize_utf8_text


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
    """
    # Construction-time normalization only: pydantic v2 skips field validators
    # on attribute assignment, and enabling ``validate_assignment`` would break
    # the interrupt/resume paths that deliberately stash non-str carriers
    # (e.g. ``InteractiveInput``) into ``arguments`` copies for execution --
    # those never reach persisted context. Poison entering through construction
    # (rails handing back parsed dicts, legacy records) is still coerced here.
    id: Optional[str]
    type: str
    name: str
    arguments: str
    index: Optional[int] = None
    response_item_id: Optional[str] = None

    @field_validator("name", "arguments", mode="before")
    @classmethod
    def _normalize_inbound(cls, value: object) -> object:
        """Normalize inbound tool fragments.

        Parsed-dict ``arguments`` (e.g. handed back by a mutation rail, or
        replayed from legacy records) are coerced back to a JSON string on
        construction; lone surrogates are stripped from every inbound string
        before persistence/WS.
        """
        if isinstance(value, dict):
            value = json.dumps(value, ensure_ascii=False)
        if isinstance(value, str):
            return sanitize_utf8_text(value)[0]
        return value
