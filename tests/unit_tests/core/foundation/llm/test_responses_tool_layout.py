# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A tool added mid-task is announced where it appeared, so each request starts as the one before."""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.foundation.llm.model_clients.openai_account_model_client import DEFAULT_OPENAI_ACCOUNT_BASE_URL
from openjiuwen.core.foundation.llm.schema.message import OPENJIUWEN_TOOL_IMAGE_CALL_IDS_METADATA
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.llm.utils import request_parameter_fallback, responses_utils
from openjiuwen.core.foundation.llm.utils.endpoint_profiles import AttachmentLimits
from openjiuwen.core.foundation.llm.utils.responses_items import saved_reply_items
from openjiuwen.core.foundation.llm.utils.responses_plan import resolve_request_plan
from openjiuwen.core.foundation.llm.utils.responses_tool_layout import tool_layout_note
from openjiuwen.core.foundation.llm.utils.responses_utils import build_request_body
from tests.unit_tests.fixtures.fake_llm_servers import fake_model_server  # noqa: F401  (a fixture)
from tests.unit_tests.fixtures.tiny_pdf import tiny_pdf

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


def _one_round_history(plan=_PLAN) -> list:
    """A history whose one reply noted that its request offered ``lookup_code`` at the top."""
    first = build_request_body(model=_MODEL, messages="Go.", tools=[LOOKUP], plan=plan)
    saved = _saved(tool_layout_note(first), plan.origin)
    return [UserMessage(content="Go."), AssistantMessage(content="Done.", metadata={"responses_items": saved})]


def test_earlier_announcement_keeps_its_position_when_the_file_limit_rebuilds_the_input():
    pdf = tiny_pdf("ACME stock code")
    url = "data:application/pdf;base64," + base64.b64encode(pdf).decode()
    limits = AttachmentLimits(max_request_file_bytes=len(pdf) - 1)
    plan = replace(_PLAN, rules=_PLAN.rules.model_copy(update={"attachment_limits": limits}))
    history = _one_round_history()
    second = build_request_body(model=_MODEL, messages=history, tools=[LOOKUP, PRICE], plan=plan)
    saved = _saved(tool_layout_note(second))
    history.append(AssistantMessage(content="Ready.", metadata={"responses_items": saved}))
    history.append(UserMessage(content=[{"type": "file", "file": {"filename": "acme.pdf", "file_data": url}}]))

    body = build_request_body(model=_MODEL, messages=history, tools=[LOOKUP, PRICE], plan=plan)

    assert _announced(body) == [(2, ["get_price"])]
    assert body["input"][3]["role"] == "assistant"
    (part,) = body["input"][4]["content"]
    assert part["type"] == "input_text"
    assert "ACME stock code" in part["text"]


class _AccountLogin:
    def resolve_access_token(self, *, force_refresh: bool = False) -> str:
        return "access-token"


def _invalid_value(refused: str, *supported: str) -> str:
    """OpenAI's refusal of an input item type, as the ChatGPT login sent it live (with fewer supported types)."""
    listed = ", ".join(f"'{name}'" for name in supported[:-1])
    return f"Invalid value: '{refused}'. Supported values are: {listed}, and '{supported[-1]}'."


# OpenRouter's refusal of an input item of an unknown type, as sent live, cut down to two of the types its
# schema lists (with the one that failed first). It names each type it takes, never the one it got.
_SCHEMA_ISSUES = [{
    "code": "invalid_union",
    "errors": [
        [{"expected": "string", "code": "invalid_type", "path": [],
          "message": "Invalid input: expected string, received array"}],
        [{"code": "invalid_union", "errors": [
            [{"code": "invalid_value", "values": ["reasoning"], "path": ["type"],
              "message": 'Invalid input: expected "reasoning"'}],
            [{"code": "invalid_value", "values": ["additional_tools"], "path": ["type"],
              "message": 'Invalid input: expected "additional_tools"'}],
        ], "path": [1], "message": "Invalid input"}],
    ],
    "path": ["input"],
    "message": "Invalid input",
}]
_OPENROUTER_SCHEMA_ERROR = {
    "error": {"code": "invalid_prompt", "message": "Invalid Responses API request"},
    "metadata": {"raw": json.dumps(_SCHEMA_ISSUES, indent=2)},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [
    pytest.param(_CONFIG, id="openai"),
    pytest.param(
        ModelClientConfig(client_provider="OpenAIAccount", api_base=DEFAULT_OPENAI_ACCOUNT_BASE_URL,
                          openai_account_auth_manager=_AccountLogin()),
        id="chatgpt_login",
    ),
])
async def test_refused_announcement_is_sent_again_with_the_tools_at_the_top(fake_model_server, monkeypatch, config):
    """A model that refuses the item gets the same tools at the end of the top-level list, then from the start."""
    warnings = []
    monkeypatch.setattr(
        request_parameter_fallback, "llm_logger", SimpleNamespace(warning=lambda message, **_: warnings.append(message))
    )
    fake_model_server.add_error(
        400, _invalid_value("additional_tools", "function_call", "message"), param="input[2]", code="invalid_value"
    )
    model = Model(config.model_copy(update={"verify_ssl": False}), ModelRequestConfig(model=_MODEL))
    history = _one_round_history(resolve_request_plan(config, model=_MODEL))

    for _ in range(2):
        await model.invoke(history, tools=[LOOKUP, PRICE])

    sent = [request.body for request in fake_model_server.requests]
    assert [(_top(body), _announced(body)) for body in sent] == [
        (["lookup_code"], [(2, ["get_price"])]),  # refused
        (["lookup_code", "get_price"], []),  # sent again
        (["lookup_code", "get_price"], []),  # this model's next request
    ]
    # Remembered with the refused fields, the refusal changes nothing else in the next request, and logs once.
    assert sent[2] == sent[1]
    assert [message.split(" model rejected ")[1] for message in warnings] == [
        "tools announced mid-task (additional_tools); retrying with those tools at the top."
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("image_first", [False, True])
@pytest.mark.parametrize("stream", [False, True])
async def test_refused_announcement_and_inline_image_are_both_remembered(fake_model_server, image_first, stream):
    """Each retry changes only the refused part, and the next request starts with both changes."""
    model = Model(_CONFIG.model_copy(update={"verify_ssl": False}), ModelRequestConfig(model=_MODEL))
    history = _one_round_history()
    history[1].tool_calls = [ToolCall(id="call_1", type="function", name="lookup_code", arguments="{}")]
    url = "https://example.test/chart.png"
    history.extend([
        ToolMessage(content="Chart ready.", tool_call_id="call_1"),
        UserMessage(content=[{"type": "image_url", "image_url": {"url": url}}],
                    metadata={OPENJIUWEN_TOOL_IMAGE_CALL_IDS_METADATA: {"0": "call_1"}}),
    ])
    image_error = "Invalid type for 'input[3].output': expected a string, but got an array instead."
    tool_error = _invalid_value("additional_tools", "function_call", "message")
    for error in ([image_error, tool_error] if image_first else [tool_error, image_error]):
        fake_model_server.add_error(400, error)

    notes = []
    for _ in range(2):
        if stream:
            chunks = [chunk async for chunk in model.stream(history, tools=[LOOKUP, PRICE])]
            reply = chunks[-1]
        else:
            reply = await model.invoke(history, tools=[LOOKUP, PRICE])
        notes.append(reply.metadata["responses_items"]["tool_layout"])

    original, retry, accepted, cached = [request.body for request in fake_model_server.requests]
    # Notes describe the first attempt of each call, including any previously cached refusals.
    assert [note["announced"] for note in notes] == [["get_price"], []]
    assert [note["top"] for note in notes] == [["lookup_code"], ["lookup_code", "get_price"]]
    assert _announced(original) == [(4, ["get_price"])]
    assert _announced(retry) == ([(5, ["get_price"])] if image_first else [])
    if image_first:
        assert retry["input"][:-1] == accepted["input"]
    else:
        assert retry["input"] == original["input"][:-1]
    assert _top(retry) == (["lookup_code"] if image_first else ["lookup_code", "get_price"])
    image = {"type": "input_image", "image_url": url}
    assert original["input"][3]["output"][-1] == image
    assert accepted["input"][3]["output"] == "Chart ready."
    assert accepted["input"][4] == {"role": "user", "content": [image]}
    assert _top(accepted) == ["lookup_code", "get_price"]
    assert _announced(accepted) == []
    assert cached == accepted


@pytest.mark.asyncio
async def test_a_refusal_is_remembered_only_once_the_retry_works(fake_model_server):
    """When the request with the tools at the top fails too, the model's next request announces again."""
    fake_model_server.add_error(
        400, _invalid_value("additional_tools", "function_call", "message"), param="input[2]", code="invalid_value"
    )
    fake_model_server.add_error(400, "The input is longer than this model's context window.")
    model = Model(_CONFIG.model_copy(update={"verify_ssl": False}), ModelRequestConfig(model=_MODEL))
    history = _one_round_history()

    with pytest.raises(BaseError):
        await model.invoke(history, tools=[LOOKUP, PRICE])
    await model.invoke(history, tools=[LOOKUP, PRICE])

    assert [_announced(request.body) for request in fake_model_server.requests] == [
        [(2, ["get_price"])],  # refused
        [],  # sent again with the tools at the top, and failed
        [(2, ["get_price"])],  # this model's next request
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "error"), [
    # Seen live: the ChatGPT login lists additional_tools among the types it takes when it refuses another one.
    pytest.param(400, {"message": _invalid_value("additional_toolz", "additional_tools", "message"),
                       "param": "input[2]", "code": "invalid_value"}, id="another_type_refused"),
    pytest.param(400, {"body": _OPENROUTER_SCHEMA_ERROR}, id="openrouter_schema_error"),
    *[
        pytest.param(status, {"message": _invalid_value("additional_tools", "message")}, id=str(status))
        for status in (401, 403, 408, 429)
    ],
    pytest.param(400, {"message": "The input is longer than this model's context window."}, id="unrelated_400"),
])
async def test_errors_that_refuse_nothing_announced_are_raised(fake_model_server, status, error):
    """No retry for an error about another item, for auth, timeouts and rate limits, or if it names no item."""
    fake_model_server.add_error(status, **error)
    model = Model(_CONFIG.model_copy(update={"verify_ssl": False}), ModelRequestConfig(model=_MODEL))

    with pytest.raises(BaseError):
        await model.invoke(_one_round_history(), tools=[LOOKUP, PRICE])

    assert [_announced(request.body) for request in fake_model_server.requests] == [[(2, ["get_price"])]]
