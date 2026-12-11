# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A tool added mid-task is announced where it appeared, so each request starts as the one before."""

from __future__ import annotations

import pytest

from openjiuwen.core.foundation.llm import AssistantMessage, ModelClientConfig, ToolMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.llm.utils import responses_utils
from openjiuwen.core.foundation.llm.utils.responses_items import saved_reply_items
from openjiuwen.core.foundation.llm.utils.responses_plan import resolve_request_plan
from openjiuwen.core.foundation.llm.utils.responses_tool_layout import tool_layout_note
from openjiuwen.core.foundation.llm.utils.responses_utils import build_request_body

_MODEL = "gpt-5.6-luna"
_CONFIG = ModelClientConfig(
    client_provider="OpenAI", api_key="mock-api-key", api_base="https://api.openai.com/v1", api_mode="responses"
)
_PLAN = resolve_request_plan(_CONFIG, model=_MODEL)


def _tool(name: str, description: str = "") -> dict:
    return {
        "type": "function",
        "name": name,
        "description": description or f"The {name} tool.",
        "parameters": {"type": "object", "properties": {}},
    }


LOOKUP, PRICE, NEWS, CHART = _tool("lookup_code"), _tool("get_price"), _tool("get_news"), _tool("draw_chart")
SEARCH = {"type": "web_search"}
# Two remote MCP servers: built-in tools of one type, told apart only by their labels.
GITHUB, SLACK = (
    {"type": "mcp", "server_label": label, "server_url": f"https://{label}.example.com/mcp",
     "require_approval": "never"}
    for label in ("github", "slack")
)


def _saved(note, origin=_PLAN.origin) -> dict:
    """The saved items of a reply whose request sent its tools as ``note`` says (no note: none)."""
    saved = saved_reply_items([], origin=origin, reasoning_tokens=0)
    return saved if note is None else {**saved, "tool_layout": note}


class _Log:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, message: str, *args) -> None:
        self.lines.append(message % args)

    def __getattr__(self, name: str):
        return lambda *args, **kwargs: None


def _task(rounds: list[list[dict]], *, keep_note=lambda round_number, note: note, origin=_PLAN.origin):
    """Run one request per round; each reply calls a tool and saves the note on how its request sent tools."""
    history = [UserMessage(content="Find the stock code of ACME, then its price.")]
    bodies = []
    for number, tools in enumerate(rounds, start=1):
        body = build_request_body(model=_MODEL, messages=history, tools=tools, plan=_PLAN)
        bodies.append(body)
        note = keep_note(number, tool_layout_note(body))
        saved = _saved(note, origin)
        call = ToolCall(id=f"call_{number}", type="function", name=tools[0]["name"], arguments="{}")
        history.append(AssistantMessage(content="", tool_calls=[call], metadata={"responses_items": saved}))
        history.append(ToolMessage(content=f"Result {number}.", tool_call_id=f"call_{number}"))
    return bodies


def _top(body: dict) -> list[str]:
    return [tool["name"] for tool in body.get("tools", [])]


def _announced(body: dict) -> list[tuple[int, list[str]]]:
    """(position in the input, tool names) for each additional_tools item."""
    return [
        (index, [tool["name"] for tool in item["tools"]])
        for index, item in enumerate(body["input"])
        if item.get("type") == "additional_tools"
    ]


@pytest.mark.parametrize(("rounds", "top", "announced"), [
    pytest.param([[LOOKUP], [LOOKUP]], ["lookup_code"], [], id="unchanged"),
    # Input: the question, then each reply's call and its result.
    pytest.param([[LOOKUP], [LOOKUP, PRICE]], ["lookup_code"], [(3, ["get_price"])], id="one_added"),
    pytest.param(
        [[LOOKUP], [LOOKUP, PRICE], [LOOKUP, PRICE, NEWS]],
        ["lookup_code"],
        [(3, ["get_price"]), (6, ["get_news"])],
        id="added_twice",
    ),
    pytest.param([[LOOKUP, NEWS], [LOOKUP, PRICE, NEWS]], ["lookup_code", "get_news"], [(3, ["get_price"])],
                 id="inserted_mid_list"),
    pytest.param([[LOOKUP, PRICE], [PRICE, LOOKUP]], ["lookup_code", "get_price"], [], id="reordered"),
])
def test_layout_keeps_what_was_sent_and_announces_the_rest(monkeypatch, rounds, top, announced):
    log = _Log()
    monkeypatch.setattr(responses_utils, "logger", log)

    bodies = _task(rounds)

    for before, after in zip(bodies, bodies[1:]):
        assert after["tools"] == before["tools"]
        assert after["instructions"] == before["instructions"]
        assert after["input"][:len(before["input"])] == before["input"]
    assert (_top(bodies[-1]), _announced(bodies[-1])) == (top, announced)
    definitions = {tool["name"]: tool for round_tools in rounds for tool in round_tools}
    for index, names in announced:
        item = {"type": "additional_tools", "role": "developer", "tools": [definitions[name] for name in names]}
        assert bodies[-1]["input"][index] == item
    assert log.lines == [
        f"Responses request announces tools added mid-task: {', '.join(names)}" for _, names in announced
    ]


def _drop_note(round_number: int, note: dict):
    return None if round_number == 1 else note


def _damage_note(**damage):
    """Round 1's note with ``damage`` written over it, as a hand-edited or third-party saved session may hold."""
    def keep_note(round_number: int, note: dict):
        return {**note, **damage} if round_number == 1 else note
    return keep_note


@pytest.mark.parametrize(("rounds", "options", "reason"), [
    pytest.param([[LOOKUP, PRICE], [LOOKUP]], {}, "tools were removed: get_price", id="removed"),
    pytest.param([[LOOKUP], [_tool("lookup_code", "Changed.")]], {}, "a tool's definition changed", id="changed"),
    pytest.param([[LOOKUP], [LOOKUP, PRICE]], {"keep_note": _drop_note},
                 "no earlier reply notes how its tools were sent", id="lost_note"),
    # A damaged note is passed over like a lost one, not read (a top of None would raise TypeError).
    pytest.param([[LOOKUP], [LOOKUP, PRICE]], {"keep_note": _damage_note(top=None)},
                 "no earlier reply notes how its tools were sent", id="damaged_note"),
    pytest.param([[LOOKUP], [LOOKUP, PRICE]], {"keep_note": _damage_note(count="1")},
                 "no earlier reply notes how its tools were sent", id="damaged_count"),
    pytest.param([[LOOKUP], [LOOKUP, PRICE]], {"origin": {**_PLAN.origin, "model": "gpt-5.6-mini"}},
                 "the last reply came from another provider, host or model", id="other_origin"),
    # The ChatGPT login takes a built-in tool in the item without an error, but the model never gets it.
    pytest.param([[LOOKUP], [LOOKUP, PRICE, SEARCH]], {}, "tools other than functions were added: web_search",
                 id="built_in_added"),
    # A built-in tool is keyed by its definition, so a changed one looks gone; the log says what changed.
    pytest.param([[LOOKUP, GITHUB], [LOOKUP, {**GITHUB, "require_approval": "always"}]], {},
                 "a tool's definition changed: mcp (github)", id="built_in_changed"),
    pytest.param([[LOOKUP, GITHUB, SLACK], [LOOKUP, GITHUB]], {}, "tools were removed: mcp", id="built_in_removed"),
])
def test_layout_resets_to_the_full_list(monkeypatch, rounds, options, reason):
    log = _Log()
    monkeypatch.setattr(responses_utils, "logger", log)

    bodies = _task(rounds, **options)

    assert bodies[-1]["tools"] == rounds[-1]
    assert _announced(bodies[-1]) == []
    assert log.lines == [f"Responses request sends the whole tool list at the top again: {reason}."]


def test_built_in_tools_of_one_type_keep_the_layout(monkeypatch):
    """Two MCP servers stay apart, so a function tool added later is still announced, and nothing resets."""
    log = _Log()
    monkeypatch.setattr(responses_utils, "logger", log)

    bodies = _task([[LOOKUP, GITHUB, SLACK], [LOOKUP, GITHUB, SLACK, PRICE]])

    assert bodies[1]["tools"] == bodies[0]["tools"] == [LOOKUP, GITHUB, SLACK]
    assert _announced(bodies[1]) == [(3, ["get_price"])]
    assert log.lines == ["Responses request announces tools added mid-task: get_price"]


@pytest.mark.parametrize(("rounds", "lines"), [
    # Nothing was laid out before, so nothing is sent "again".
    pytest.param([[LOOKUP, _tool("lookup_code", "Twice.")]], [], id="first_request"),
    pytest.param([[LOOKUP], [LOOKUP, _tool("lookup_code", "Twice.")]],
                 ["Responses request sends the whole tool list at the top again: the tools have no unique names."],
                 id="after_a_layout"),
])
def test_tools_without_unique_names_go_at_the_top(monkeypatch, rounds, lines):
    log = _Log()
    monkeypatch.setattr(responses_utils, "logger", log)

    bodies = _task(rounds)

    assert bodies[-1]["tools"] == rounds[-1]
    assert _announced(bodies[-1]) == []
    assert log.lines == lines


def test_layout_resets_when_a_context_cut_drops_an_announcement(monkeypatch):
    """An earlier reply that an announcement went with is gone, so the history no longer matches the last note.

    A cut of the last reply only is no reset: the tools it announced are announced again at the end.
    """
    log = _Log()
    monkeypatch.setattr(responses_utils, "logger", log)
    history = [UserMessage(content="Go.")]
    for number, tools in enumerate([[LOOKUP], [LOOKUP, PRICE], [LOOKUP, PRICE]], start=1):
        body = build_request_body(model=_MODEL, messages=history, tools=tools, plan=_PLAN)
        saved = _saved(tool_layout_note(body))
        history.append(AssistantMessage(content=f"Step {number}.", metadata={"responses_items": saved}))
    # A context window replaces reply 2, which the announcement of get_price went with, by a summary.
    history[2] = AssistantMessage(content="Summary.")

    body = build_request_body(model=_MODEL, messages=history, tools=[LOOKUP, PRICE], plan=_PLAN)
    after_last_cut = build_request_body(model=_MODEL, messages=history[:3], tools=[LOOKUP, PRICE], plan=_PLAN)

    assert (_top(body), _announced(body)) == (["lookup_code", "get_price"], [])
    assert log.lines[-2:] == [
        "Responses request sends the whole tool list at the top again: "
        "an earlier announcement is no longer in the history.",
        "Responses request announces tools added mid-task: get_price",
    ]
    assert (_top(after_last_cut), _announced(after_last_cut)) == (["lookup_code"], [(3, ["get_price"])])
