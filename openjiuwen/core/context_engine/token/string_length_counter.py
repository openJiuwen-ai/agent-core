# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Last-resort deterministic token estimate based on Unicode string length."""

from __future__ import annotations

from typing import List

from openjiuwen.core.context_engine.content_sanitize import sanitize_content_for_text
from openjiuwen.core.context_engine.token.base import TokenCounter
from openjiuwen.core.foundation.llm import BaseMessage
from openjiuwen.core.foundation.tool import ToolInfo


class StringLengthCounter(TokenCounter):
    """Count canonical serialized text by Unicode code-point length."""

    measurement_source = "string_length_fallback"
    measurement_estimated = True
    measurement_tokenizer = "unicode_codepoints"

    def __init__(self, *, model: str = "", fallback_reason: str | None = None) -> None:
        self._model = model
        self.measurement_fallback_reason = fallback_reason

    def count(self, text: str, *, model: str = "", **kwargs) -> int:
        return len(str(text)) // 3

    def count_messages(self, messages: List[BaseMessage], *, model: str = "", **kwargs) -> int:
        return self._count_messages_default(messages, content_formatter=self._content_text, model=model, **kwargs)

    def count_tools(self, tools: List[ToolInfo], *, model: str = "", **kwargs) -> int:
        return self._count_tools_default(tools, model=model, **kwargs)

    @staticmethod
    def _content_text(content: object) -> str:
        if isinstance(content, str):
            return sanitize_content_for_text(content)
        if isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict):
                    parts.append(str(part.get("text") or part.get("type") or ""))
            return "\n".join(parts)
        return str(content or "")


__all__ = ["StringLengthCounter"]
