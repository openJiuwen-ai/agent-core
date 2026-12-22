# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Single source of truth for how message content is priced by token counters.

Counters must price what the model client actually sends. Model-visible plain
text (a ``str`` content, a ``str`` part, or a ``text`` block) is therefore
priced verbatim, including any embedded ``data:`` URL. Only structured image
blocks are priced by pixel dimensions, and unknown non-text dict blocks are
priced from their sanitized compact JSON so that a novel block shape cannot
smuggle an image payload in as text.

Internal helper: intentionally not exported from the package ``__init__``.
"""

from __future__ import annotations

import json
from typing import Any

from openjiuwen.core.context_engine.content_sanitize import sanitize_value_for_text
from openjiuwen.core.context_engine.token.image_tokens import estimate_image_block_tokens, is_image_block


def split_content_for_token_counting(content: Any) -> tuple[str, list[str], int]:
    """Split message content into ``(text, unknown_block_jsons, image_tokens)``.

    Branch order is part of the contract:

    1. ``str`` content: returned verbatim as text.
    2. ``list`` content, per part:
       image block (priced by pixels only, never as text, even if it also has
       a ``text`` key) > ``str`` part (verbatim) > text-like dict (verbatim
       ``text`` value) > other dict (sanitized compact JSON, unknown block).
       Other element types are ignored.
    3. Any other type: ``str(content or "")``.
    """
    if isinstance(content, str):
        return content, [], 0
    if not isinstance(content, list):
        return str(content or ""), [], 0

    text_parts: list[str] = []
    unknown_blocks: list[str] = []
    image_tokens = 0
    for part in content:
        if is_image_block(part):
            image_tokens += estimate_image_block_tokens(part)
        elif isinstance(part, str):
            text_parts.append(part)
        elif isinstance(part, dict) and (part.get("type") == "text" or "text" in part):
            text_parts.append(str(part.get("text") or ""))
        elif isinstance(part, dict):
            sanitized = sanitize_value_for_text(part)
            unknown_blocks.append(json.dumps(sanitized, ensure_ascii=False, separators=(",", ":")))
    return "\n".join(text_parts), unknown_blocks, image_tokens


def content_to_countable_text(content: Any) -> str:
    """Flatten the text and unknown-block channels into one string for text-only counters.

    Image tokens are excluded; callers price them separately.
    """
    text, unknown_blocks, _ = split_content_for_token_counting(content)
    if not unknown_blocks:
        return text
    return "\n".join(part for part in (text, *unknown_blocks) if part)
