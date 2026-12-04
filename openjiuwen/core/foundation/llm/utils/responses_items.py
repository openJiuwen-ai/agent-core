# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The output items of a Responses reply, saved on the reply message.

Each assistant reply read from the Responses API carries its output items in
``metadata["responses_items"]``::

    {
        "version": 1,
        "origin": {"provider": "openai", "host": "api.openai.com", "model": "gpt-5.4"},
        "reasoning_tokens": 812,
        "items": [
            {"type": "reasoning", "id": "rs_1", "summary": [...], "encrypted_content": "..."},
            {"type": "function_call", "call_id": "call_1", "name": "search", "status": "completed"},
        ],
    }

``origin`` names the provider key, the API host and the requested model. Each item
keeps only what the message does not hold already. Reasoning items, and item types
agent-core does not read, are kept whole. A message item keeps ``role``, ``status``
and ``phase``: its text is the message's ``content``. A function-call item keeps
``call_id``, ``name`` and ``status``: its arguments and item id are on the message's
``ToolCall``. The value is plain JSON, so it survives every message store.
"""

from __future__ import annotations

import copy
from typing import Any, Iterable, Mapping
from urllib.parse import urlparse

RESPONSES_ITEMS_KEY = "responses_items"
RESPONSES_ITEMS_VERSION = 1

# Fields a saved item keeps, by item type. Any other type is kept whole.
_KEPT_FIELDS = {
    "message": ("role", "status", "phase"),
    "function_call": ("call_id", "name", "status"),
}


def saved_reply_items(
    items: Iterable[Any],
    *,
    origin: Mapping[str, str],
    reasoning_tokens: int,
) -> dict[str, Any]:
    """The ``responses_items`` value for a reply's output items (anything but a dict is skipped)."""
    return {
        "version": RESPONSES_ITEMS_VERSION,
        "origin": dict(origin),
        "reasoning_tokens": reasoning_tokens,
        "items": [_saved_item(item) for item in items if isinstance(item, dict)],
    }


def reply_origin(*, provider: str, api_base: str, model: str) -> dict[str, str]:
    """Where a reply comes from: the provider key, the host of ``api_base`` and the requested model."""
    raw = str(api_base or "").strip()
    netloc = urlparse(raw if "://" in raw else f"//{raw}").netloc
    # Without any user info; the port stays, since two local servers may differ only by port.
    host = netloc.rsplit("@", 1)[-1].lower()
    return {"provider": provider, "host": host, "model": model}


def _saved_item(item: dict[str, Any]) -> dict[str, Any]:
    item_type = item.get("type")
    kept = _KEPT_FIELDS.get(item_type) if isinstance(item_type, str) else None
    if kept is None:
        return copy.deepcopy(item)
    saved = {"type": item_type}
    saved.update({field: item[field] for field in kept if item.get(field) is not None})
    return saved
