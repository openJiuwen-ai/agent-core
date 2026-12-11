# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Where each tool goes in a Responses request, so a tool added mid-task keeps the cached start.

OpenAI puts the top-level ``tools`` list at the very start of the prompt, so any change to it
throws away the whole cached prompt. Where the provider takes it (documented by OpenAI and Kimi,
used by OpenAI's Codex client on the ChatGPT login), a tool that wasn't in the previous request is
announced instead with an input item at the point it first appeared::

    {"type": "additional_tools", "role": "developer", "tools": [...]}

The top-level list and everything sent before stay byte for byte the same.

The client keeps no state. Each reply notes the layout of the request it answers, in its saved
items (``responses_items["tool_layout"]``, see :func:`tool_layout_note` and
:func:`add_tool_layout_note`)::

    {"top": ["search", "open"], "announced": ["get_price"], "count": 3, "digest": "<sha256>"}

``top`` names the top-level tools in order, ``announced`` the tools announced at the end of that
request's input (just before the reply), ``count`` every definition the request sent and
``digest`` a hash of them all, top-level first, then the announcements in input order.
:func:`plan_tool_layout` rebuilds the next request from those notes: the same top-level list,
each earlier announcement again just before the reply it was made for, and the new tools at the
end. Tools are matched by name; a tool without one (a built-in tool) by its type and a hash of its
whole definition, so two of one type, such as two MCP servers, stay apart.

Only function tools are announced. The ChatGPT login takes a built-in tool such as
``web_search`` in the item without an error, but the model never gets it.

It sends the whole list at the top again, as before, when a tool was removed or its definition
changed, when a tool other than a function was added, when the last reply came from another
provider, host or model, when the history lost an earlier announcement (a context cut) or holds
no note at all. A reply without a note (from a
request without tools, or with announcing off) is passed over.

Nothing here does I/O or logs.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping, Optional, Sequence

from openjiuwen.core.foundation.llm.schema.message import BaseMessage
from openjiuwen.core.foundation.llm.utils.request_sanitizer import clean_unicode
from openjiuwen.core.foundation.llm.utils.responses_items import RESPONSES_ITEMS_KEY, RESPONSES_ITEMS_VERSION

TOOL_LAYOUT_KEY = "tool_layout"
ANNOUNCEMENT_TYPE = "additional_tools"

# The key of a tool without a name (see ``_tool_key``): its type, then a hash of its definition.
_UNNAMED_KEY = re.compile(r"(.+)#[0-9a-f]{12}")


@dataclass(frozen=True)
class ToolLayout:
    """Where each tool of one request goes.

    Attributes:
        tools: The top-level ``tools`` list.
        earlier: Announcement items sent again, by the position (in the request's messages) of
            the reply each one was made for; each goes just before that reply's first item.
        added: The tools announced at the end of the input, in the order they are offered.
        reset_reason: Why the whole list went to the top again, when an earlier layout was dropped.
    """

    tools: list[dict[str, Any]]
    earlier: dict[int, dict[str, Any]] = field(default_factory=dict)
    added: list[dict[str, Any]] = field(default_factory=list)
    reset_reason: Optional[str] = None


def announcement_item(tools: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The input item that announces ``tools`` from its position on."""
    return {"type": ANNOUNCEMENT_TYPE, "role": "developer", "tools": list(tools)}


def plan_tool_layout(
    messages: Any,
    tools: Sequence[dict[str, Any]],
    *,
    origin: Mapping[str, str],
) -> ToolLayout:
    """Lay out ``tools`` (Responses definitions) for a request with ``messages`` to ``origin``.

    ``messages`` is what the request is built from; the notes on its replies' saved items say
    how the earlier requests were laid out. See the module docstring for the rules.
    """
    tools = list(tools)
    replies = list(_saved_replies(messages))
    base = None
    for index in range(len(replies) - 1, -1, -1):
        _, saved = replies[index]
        if saved.get("origin") != dict(origin):
            return ToolLayout(tools, reset_reason="the last reply came from another provider, host or model")
        note = _note(saved)
        if note is not None:
            base = index, note
            break
    if base is None:
        # The first request, or a history without notes: nothing to keep the same.
        reason = "no earlier reply notes how its tools were sent" if replies else None
        return ToolLayout(tools, reset_reason=reason)

    by_key: dict[str, dict[str, Any]] = {}
    for tool in tools:
        key = _tool_key(tool)
        if key is None or key in by_key:
            return ToolLayout(tools, reset_reason="the tools have no unique names")
        by_key[key] = tool

    base_index, base_note = base
    top = base_note["top"]
    runs: list[tuple[int, list[str]]] = []
    for position, saved in reversed(replies[:base_index + 1]):
        if saved.get("origin") != dict(origin):
            return ToolLayout(tools, reset_reason="an earlier reply came from another provider, host or model")
        note = _note(saved)
        if note is None:
            continue
        if note["announced"]:
            runs.append((position, note["announced"]))
        if note["count"] == len(note["top"]):
            # That request announced nothing: its layout started there.
            break
    runs.reverse()

    known = list(top) + [name for _, names in runs for name in names]
    removed = [name for name in known if name not in by_key]
    if removed:
        offered = [tool for key, tool in by_key.items() if key not in known]
        return ToolLayout(tools, reset_reason=_removal_reason(removed, offered))
    if len(known) != base_note["count"] or len(set(known)) != len(known):
        return ToolLayout(tools, reset_reason="an earlier announcement is no longer in the history")
    if _digest([by_key[name] for name in known]) != base_note["digest"]:
        return ToolLayout(tools, reset_reason="a tool's definition changed")

    known_names = set(known)
    added = [(key, tool) for key, tool in by_key.items() if key not in known_names]
    not_functions = [_label(tool) for _, tool in added if tool.get("type") != "function"]
    if not_functions:
        return ToolLayout(tools, reset_reason=f"tools other than functions were added: {', '.join(not_functions)}")
    return ToolLayout(
        tools=[by_key[name] for name in top],
        earlier={position: announcement_item([by_key[name] for name in names]) for position, names in runs},
        added=[tool for _, tool in added],
    )


def tool_layout_note(body: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The note a reply to ``body`` saves about its request's tools, or None when it offered none."""
    top = [tool for tool in body.get("tools") or [] if isinstance(tool, dict)]
    inputs = body.get("input") if isinstance(body.get("input"), list) else []
    items = [item for item in inputs if is_announcement(item)]
    if not top and not items:
        return None
    trailing: list[dict[str, Any]] = []
    for item in reversed(inputs):
        if not is_announcement(item):
            break
        trailing = _announced_tools(item) + trailing
    sent = top + [tool for item in items for tool in _announced_tools(item)]
    top_names = [_tool_key(tool) for tool in top]
    announced = [_tool_key(tool) for tool in trailing]
    if any(name is None for name in top_names + announced):
        return None
    return {"top": top_names, "announced": announced, "count": len(sent), "digest": _digest(sent)}


def add_tool_layout_note(reply: Any, note: Optional[Mapping[str, Any]]) -> None:
    """Put ``note`` into the saved items of ``reply`` (a message or chunk) when it has some.

    Of a reply, only the ``invoke`` message and the closing chunk of a stream hold saved items.
    """
    metadata = getattr(reply, "metadata", None)
    saved = metadata.get(RESPONSES_ITEMS_KEY) if note is not None and isinstance(metadata, dict) else None
    if isinstance(saved, Mapping):
        metadata[RESPONSES_ITEMS_KEY] = {**saved, TOOL_LAYOUT_KEY: copy.deepcopy(dict(note))}


def is_announcement(item: Any) -> bool:
    """Whether ``item`` is an ``additional_tools`` input item."""
    return isinstance(item, Mapping) and item.get("type") == ANNOUNCEMENT_TYPE


def without_announcements(body: Mapping[str, Any]) -> dict[str, Any]:
    """``body`` with every announced tool moved to the end of the top-level list, in input order.

    The ``additional_tools`` items leave the input. A body without them comes back as it is.
    """
    inputs = body.get("input") if isinstance(body.get("input"), list) else []
    items = [item for item in inputs if is_announcement(item)]
    if not items:
        return dict(body)
    folded = dict(body)
    folded["input"] = [item for item in inputs if not is_announcement(item)]
    folded["tools"] = list(body.get("tools") or []) + [tool for item in items for tool in _announced_tools(item)]
    return folded


def _saved_replies(messages: Any) -> Iterator[tuple[int, Mapping[str, Any]]]:
    """(position, saved items) for each message of ``messages`` that holds saved reply items."""
    if not isinstance(messages, list):
        return
    for position, message in enumerate(messages):
        if isinstance(message, BaseMessage):
            metadata = message.metadata
        elif isinstance(message, Mapping):
            metadata = message.get("metadata")
        else:
            continue
        saved = metadata.get(RESPONSES_ITEMS_KEY) if isinstance(metadata, Mapping) else None
        if isinstance(saved, Mapping) and saved.get("version") == RESPONSES_ITEMS_VERSION:
            yield position, saved


def _note(saved: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The tool layout note in ``saved``, or None when it has none or it is damaged."""
    note = saved.get(TOOL_LAYOUT_KEY)
    if not isinstance(note, Mapping):
        return None
    top, announced, count, digest = (note.get(key) for key in ("top", "announced", "count", "digest"))
    valid = (
        _names(top),
        _names(announced),
        isinstance(count, int) and not isinstance(count, bool),
        isinstance(digest, str),
    )
    if not all(valid):
        return None
    return {"top": list(top), "announced": list(announced), "count": count, "digest": digest}


def _names(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(name, str) and name for name in value)


def _tool_key(tool: Any) -> Optional[str]:
    """How ``tool`` is matched across requests (see the module docstring), or None when it can't be."""
    if not isinstance(tool, Mapping):
        return None
    name = tool.get("name")
    if isinstance(name, str) and name:
        return name
    kind = tool.get("type")
    return f"{kind}#{_digest([tool])[:12]}" if isinstance(kind, str) and kind else None


def _label(tool: Mapping[str, Any]) -> str:
    """How ``tool`` is named in a log line: by name, else by type and, for an MCP server, its label."""
    if tool.get("name"):
        return str(tool["name"])
    label = tool.get("server_label")
    return f"{tool.get('type')} ({label})" if label else str(tool.get("type"))


def _removal_reason(removed: Sequence[str], offered: Sequence[Mapping[str, Any]]) -> str:
    """Why the whole list goes at the top again when the tools keyed ``removed`` are gone.

    ``offered`` are the tools new to this request. A built-in tool whose definition changed gets a new
    key, so it looks gone, with a new tool of its type offered: that is reported as a change, named by
    the new tool. A built-in tool really gone is named by its type alone; the note keeps only its key.
    """
    unnamed = [tool for tool in offered if not tool.get("name")]
    gone, changed = [], []
    for key in removed:
        match = _UNNAMED_KEY.fullmatch(key)
        same_type = next((tool for tool in unnamed if match and tool.get("type") == match.group(1)), None)
        if same_type is None:
            gone.append(match.group(1) if match else key)
        else:
            unnamed.remove(same_type)
            changed.append(_label(same_type))
    reasons = [f"tools were removed: {', '.join(gone)}"] if gone else []
    if changed:
        reasons.append(f"a tool's definition changed: {', '.join(changed)}")
    return "; ".join(reasons)


def _announced_tools(item: Mapping[str, Any]) -> list[dict[str, Any]]:
    tools = item.get("tools")
    return [tool for tool in tools if isinstance(tool, dict)] if isinstance(tools, list) else []


def _digest(definitions: Sequence[Any]) -> str:
    # Cleaned as the request body is, so a note made from the body matches the plan's own hash.
    text = json.dumps(clean_unicode(list(definitions)), sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
