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

Where a request may announce tools added mid-task, the value also holds ``tool_layout``: a short
note on how that request sent its tools (see :mod:`responses_tool_layout`).

Stores keep the items whole. A Chat request and the logs leave them out
(:func:`without_reply_items`); exported traces show their count and types
(:func:`reply_items_summary`), and recorded request bodies leave out each sealed
copy (:func:`body_without_sealed_reasoning`).
"""

from __future__ import annotations

import copy
import hashlib
from typing import Any, Container, Iterable, Mapping, Optional
from urllib.parse import urlparse

from openjiuwen.core.foundation.llm.schema.message import OPENJIUWEN_TOOL_ATTACHMENTS_METADATA, BaseMessage
from openjiuwen.core.foundation.llm.utils.endpoint_profiles import responses_rules_for_origin

RESPONSES_ITEMS_KEY = "responses_items"
RESPONSES_ITEMS_VERSION = 1

# Fields of a reasoning item that hold a sealed copy: OpenAI's, and the one OpenRouter uses for some models.
_SEALED_FIELDS = ("encrypted_content", "signature")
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
    text_streamed: Container[int] = (),
) -> dict[str, Any]:
    """The ``responses_items`` value for a reply's output items.

    Anything but a dict is skipped, and so is a message item the reply got no text for: saved, it
    would look like a message whose text was removed later, and the reasoning before it would be
    dropped instead of going before the next item. A stream may send a message's text only as
    deltas, so a message item without text of its own is kept when its place in ``items`` is in
    ``text_streamed``.
    """
    return {
        "version": RESPONSES_ITEMS_VERSION,
        "origin": dict(origin),
        "reasoning_tokens": reasoning_tokens,
        "items": [
            _saved_item(item)
            for place, item in enumerate(items)
            if isinstance(item, dict) and (place in text_streamed or not _is_empty_message(item))
        ],
    }


def reply_origin(*, provider: str, api_base: str, model: str) -> dict[str, str]:
    """Where a reply comes from: the provider key, the host of ``api_base`` and the requested model."""
    raw = str(api_base or "").strip()
    netloc = urlparse(raw if "://" in raw else f"//{raw}").netloc
    # Without any user info; the port stays, since two local servers may differ only by port.
    host = netloc.rsplit("@", 1)[-1].lower()
    return {"provider": provider, "host": host, "model": model}


def without_reply_items(messages: Any) -> Any:
    """``messages`` without saved reply items: one message (object or dict), a list of them, or anything else.

    Only ``metadata["responses_items"]`` is left out; the rest of the metadata stays. A message
    that holds the key is copied, so the caller's messages never change. Anything that holds no
    key comes back as it is, a list too when none of its messages holds the key.
    """
    if isinstance(messages, list):
        kept = [_without_items(message) for message in messages]
        return messages if all(new is old for new, old in zip(kept, messages)) else kept
    return _without_items(messages)


def reply_items_summary(metadata: Any) -> Any:
    """Trace metadata without stored tool attachments and with saved reply items reduced to counts and types.

    Any other value under the reply items key (another version, or a damaged store) is cut down to
    its ``version`` and the length of its ``items`` list (0 without one). Metadata without either key
    comes back as it is.
    """
    if not isinstance(metadata, Mapping):
        return metadata
    if OPENJIUWEN_TOOL_ATTACHMENTS_METADATA in metadata:
        metadata = dict(metadata)
        del metadata[OPENJIUWEN_TOOL_ATTACHMENTS_METADATA]
    if RESPONSES_ITEMS_KEY not in metadata:
        return metadata
    saved = metadata[RESPONSES_ITEMS_KEY]
    version = saved.get("version") if isinstance(saved, Mapping) else None
    items = saved.get("items") if isinstance(saved, Mapping) else None
    count = len(items) if isinstance(items, list) else 0
    if version == RESPONSES_ITEMS_VERSION and isinstance(items, list):
        summary = {"count": count, "types": [item.get("type") for item in items if isinstance(item, Mapping)]}
    else:
        summary = {"version": version, "count": count}
    return {**metadata, RESPONSES_ITEMS_KEY: summary}


def saved_items_value(metadata: Any) -> Optional[Mapping[str, Any]]:
    """The saved reply items in ``metadata`` when agent-core can read them (version 1 with an
    ``items`` list), else None.
    """
    if not isinstance(metadata, Mapping):
        return None
    saved = metadata.get(RESPONSES_ITEMS_KEY)
    if not isinstance(saved, Mapping) or saved.get("version") != RESPONSES_ITEMS_VERSION:
        return None
    return saved if isinstance(saved.get("items"), list) else None


def reasoning_texts(item: Mapping[str, Any]) -> list[str]:
    """Readable reasoning of a reasoning item, one entry per non-empty part.

    Some providers (DeepSeek and GLM, for example) send it as ``content[]`` ``reasoning_text``
    parts, others as ``summary`` parts. An item with both usually holds the same reasoning twice,
    or a summary of the raw text, so ``content`` is used when it has text, else ``summary``.
    """
    texts: list[str] = []
    content = item.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, Mapping) and part.get("type") == "reasoning_text" and part.get("text"):
                texts.append(str(part.get("text")))

    summary = item.get("summary")
    if not texts and isinstance(summary, list):
        for part in summary:
            if isinstance(part, str) and part:
                texts.append(part)
            elif isinstance(part, Mapping) and part.get("text"):
                texts.append(str(part.get("text")))

    text = item.get("text")
    if text:
        texts.append(str(text))
    return texts


def is_sealed_reasoning(item: Mapping[str, Any]) -> bool:
    """Whether a reasoning item holds a sealed copy, readable only by the model that wrote it."""
    return any(item.get(name) for name in _SEALED_FIELDS)


def sealed_copy_key(item: Mapping[str, Any]) -> str:
    """What a client remembers a refused sealed copy by: its item id, or, without one, a hash of the copy."""
    item_id = str(item.get("id") or "").strip()
    if item_id:
        return item_id
    sealed = "\n".join(str(item.get(name) or "") for name in _SEALED_FIELDS)
    return "sha256:" + hashlib.sha256(sealed.encode("utf-8")).hexdigest()


def saved_reasoning_budget(metadata: Any) -> tuple[str, int]:
    """What a reply's saved reasoning adds to the context when it is sent back.

    Where the next request goes is not known here, so the count assumes it goes back to the
    endpoint the reply came from (its saved origin), as it usually does. That endpoint's row of
    the Responses rules table decides:

    - A row that sends nothing back gives ``("", 0)``.
    - A ``"text"`` row gives the readable text of the reasoning items, and 0.
    - A row that sends sealed copies gives the readable text too, and the reply's
      ``reasoning_tokens`` when one of its items holds a sealed copy: the whole sealed copy
      goes back, and its size is known only as that token count. The counter takes the
      larger of the two, since the summary in the same item is far shorter.

    Metadata without readable saved items gives ``("", 0)``.
    """
    saved = saved_items_value(metadata)
    if saved is None:
        return "", 0
    shape = responses_rules_for_origin(saved.get("origin")).reasoning_replay
    if shape == "none":
        return "", 0
    texts: list[str] = []
    sealed = False
    for item in saved["items"]:
        if not isinstance(item, Mapping) or item.get("type") != "reasoning":
            continue
        texts.extend(reasoning_texts(item))
        sealed = sealed or (shape != "text" and is_sealed_reasoning(item))
    tokens = saved.get("reasoning_tokens")
    sealed_tokens = tokens if sealed and isinstance(tokens, int) and tokens > 0 else 0
    return "\n\n".join(texts), sealed_tokens


def body_without_sealed_reasoning(body: Any) -> Any:
    """A Responses request body for traces: each input item's sealed copy cut down to its length.

    Each field :func:`is_sealed_reasoning` reads (``encrypted_content``, and OpenRouter's
    ``signature``) becomes ``"<N characters left out>"``. A body without one comes back as it
    is; otherwise it is copied, so the body that is sent never changes.
    """
    if not isinstance(body, Mapping) or not isinstance(body.get("input"), list):
        return body
    items = body["input"]
    kept = [_without_sealed_copy(item) for item in items]
    if all(new is old for new, old in zip(kept, items)):
        return body
    return {**body, "input": kept}


def _without_sealed_copy(item: Any) -> Any:
    if not isinstance(item, Mapping):
        return item
    cut = {name: f"<{len(item[name])} characters left out>"
           for name in _SEALED_FIELDS if isinstance(item.get(name), str)}
    return {**item, **cut} if cut else item


def _without_items(message: Any) -> Any:
    if isinstance(message, BaseMessage):
        metadata = message.metadata
    elif isinstance(message, dict):
        metadata = message.get("metadata")
    else:
        return message
    if not isinstance(metadata, Mapping) or RESPONSES_ITEMS_KEY not in metadata:
        return message
    rest = {key: value for key, value in metadata.items() if key != RESPONSES_ITEMS_KEY}
    if isinstance(message, dict):
        return {**message, "metadata": rest}
    return message.model_copy(update={"metadata": rest})


def _is_empty_message(item: Mapping[str, Any]) -> bool:
    """Whether an output item is a message with no text in any part (``output_text`` or ``refusal``)."""
    if item.get("type") != "message":
        return False
    content = item.get("content")
    if isinstance(content, str):
        return not content
    parts = content if isinstance(content, list) else []
    return not any(isinstance(part, Mapping) and (part.get("text") or part.get("refusal")) for part in parts)


def _saved_item(item: dict[str, Any]) -> dict[str, Any]:
    item_type = item.get("type")
    kept = _KEPT_FIELDS.get(item_type) if isinstance(item_type, str) else None
    if kept is None:
        return copy.deepcopy(item)
    saved = {"type": item_type}
    saved.update({field: item[field] for field in kept if item.get(field) is not None})
    return saved
