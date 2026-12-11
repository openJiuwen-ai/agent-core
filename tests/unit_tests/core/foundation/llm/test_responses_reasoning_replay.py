# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Each earlier reply's reasoning goes back with its tool calls, in the shape the endpoint takes (design 5.4)."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.foundation.llm.model_clients.openai_account_model_client import (
    DEFAULT_OPENAI_ACCOUNT_BASE_URL,
    OpenAIAccountModelClient,
)
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.schema.config import ReasoningConfig
from openjiuwen.core.foundation.llm.utils import responses_utils
from openjiuwen.core.foundation.llm.utils.responses_items import saved_reply_items
from openjiuwen.core.foundation.llm.utils.responses_plan import request_origin, resolve_request_plan
from openjiuwen.core.foundation.llm.utils.responses_utils import convert_messages
from tests.unit_tests.fixtures.fake_llm_servers import FakeToolCall, fake_model_server  # noqa: F401  (a fixture)

_MODEL = "gpt-5.6-luna"
_OPENAI = {"client_provider": "OpenAI", "api_key": "mock-api-key", "api_base": "https://api.openai.com/v1"}
_OPENROUTER = {"client_provider": "OpenRouter", "api_key": "mock-api-key", "api_base": "https://openrouter.ai/api/v1"}
_DEEPSEEK = {"client_provider": "DeepSeek", "api_key": "mock-api-key", "api_base": "https://api.deepseek.com"}
_DASHSCOPE = {"client_provider": "DashScope", "api_key": "mock-api-key",
              "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1"}
_MOONSHOT = {"client_provider": "Moonshot", "api_key": "mock-api-key", "api_base": "https://api.moonshot.ai/v1"}
_SELF_HOSTED = {"client_provider": "OpenAI", "api_key": "mock-api-key", "api_base": "http://localhost:8000/v1"}


class _AccountLogin:
    def resolve_access_token(self, *, force_refresh: bool = False) -> str:
        return "access-token"


_CHATGPT_BY_PROVIDER = {"client_provider": "OpenAIAccount", "api_base": DEFAULT_OPENAI_ACCOUNT_BASE_URL}
_CHATGPT_BY_AUTH_MODE = {"client_provider": "OpenAI", "auth_mode": "openai_account_oauth",
                         "api_base": DEFAULT_OPENAI_ACCOUNT_BASE_URL}


def _config(client: dict[str, Any], **fields: Any) -> ModelClientConfig:
    return ModelClientConfig(api_mode="responses", verify_ssl=False, **client, **fields)


def _sealed(text: str, sealed: str = "gAAAA-sealed", item_id: str = "rs_1") -> dict[str, Any]:
    return {"type": "reasoning", "id": item_id, "summary": [{"type": "summary_text", "text": text}],
            "encrypted_content": sealed}


def _readable(text: str) -> dict[str, Any]:
    return {"type": "reasoning", "summary": [], "content": [{"type": "reasoning_text", "text": text}]}


def _earlier_reasoning(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": [{"type": "output_text", "text": f"[Earlier reasoning]\n{text}"}]}


def _reply(*items: dict[str, Any], origin: dict[str, str], content: str = "", call_ids: tuple[str, ...] = ("call_1",),
           version: int = 1, answered: str | None = None) -> AssistantMessage:
    """A stored reply with tool calls and the items saved with it; ``answered`` is the model that answered."""
    calls = [ToolCall(id=call_id, type="function", name="get_weather", arguments='{"city": "Paris"}', index=number)
             for number, call_id in enumerate(call_ids)]
    saved = {"version": version, "origin": origin, "reasoning_tokens": 40, "items": list(items)}
    return AssistantMessage(content=content, tool_calls=calls, metadata={"responses_items": saved},
                            response_model=answered)


def _call(call_id: str = "call_1") -> dict[str, Any]:
    return {"type": "function_call", "call_id": call_id, "name": "get_weather", "status": "completed"}


def _sent_input(history: list, client: dict[str, Any], *, model: str = _MODEL, **fields: Any) -> list[dict]:
    plan = resolve_request_plan(_config(client, **fields), model=model)
    return convert_messages([UserMessage(content="Weather?"), *history], plan=plan)[1]


def _reasoning_and_calls(items: list[dict]) -> list[dict]:
    """The sent items that are not the question or a tool result: reasoning, earlier-reasoning text, tool calls."""
    return [item for item in items if item.get("type") != "function_call_output" and item.get("role") != "user"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("client", "sent_reasoning"), [
    pytest.param(_OPENAI, lambda number, text: [{**_sealed(text, f"sealed-{number}", f"rs_fake_{number}")}],
                 id="openai_sealed"),
    pytest.param(_OPENROUTER, lambda number, text: [{**_sealed(text, f"sealed-{number}", f"rs_fake_{number}")}],
                 id="openrouter_sealed"),
    pytest.param(_DEEPSEEK, lambda number, text: [_readable(text)], id="deepseek_text"),
    pytest.param(_SELF_HOSTED, lambda number, text: [], id="unknown_server_none"),
])
async def test_a_three_round_tool_loop_sends_each_reasoning_back_before_its_call(
    fake_model_server, client, sent_reasoning
):
    """V-06 through the real client: round 3 carries both earlier rounds' reasoning, each just before its call."""
    # As OpenAI does, the server sends a sealed copy only where the request asks for one.
    fake_model_server.seal_only_when_asked = True
    fake_model_server.add_reply(reasoning="Paris first.", sealed_reasoning="sealed-1",
                                tool_calls=[FakeToolCall("get_weather", {"city": "Paris"}, call_id="call_1")])
    fake_model_server.add_reply(reasoning="Now Rome.", sealed_reasoning="sealed-2",
                                tool_calls=[FakeToolCall("get_weather", {"city": "Rome"}, call_id="call_2")])
    fake_model_server.add_reply(text="Sunny in both.")
    model = Model(_config(client), ModelRequestConfig(model=_MODEL, reasoning=ReasoningConfig(effort="high")))

    messages: list = [UserMessage(content="Weather in Paris and Rome?")]
    for _ in range(3):
        reply = await model.invoke(messages)
        messages.append(reply)
        messages.extend(ToolMessage(content="Sunny.", tool_call_id=call.id) for call in reply.tool_calls or [])

    assert reply.content == "Sunny in both."
    first, _, third = (request.body["input"] for request in fake_model_server.requests)
    assert [item for item in first if item.get("type") == "reasoning"] == []
    paris = {"type": "function_call", "id": "fc_fake_1_1", "call_id": "call_1", "name": "get_weather",
             "arguments": '{"city": "Paris"}'}
    rome = {"type": "function_call", "id": "fc_fake_2_1", "call_id": "call_2", "name": "get_weather",
            "arguments": '{"city": "Rome"}'}
    assert _reasoning_and_calls(third) == [
        *sent_reasoning(1, "Paris first."), paris, *sent_reasoning(2, "Now Rome."), rome
    ]


_SAVED_ON_OPENAI = request_origin(_config(_OPENAI), model=_MODEL)
_SAVED_ON_CHATGPT = request_origin(_config(_CHATGPT_BY_PROVIDER), model=_MODEL)


@pytest.mark.parametrize(("saved_origin", "client", "model", "fields", "sent"), [
    pytest.param(_SAVED_ON_OPENAI, _OPENAI, _MODEL, {}, [_sealed("Plan.")], id="same_model_gets_the_sealed_item"),
    pytest.param(_SAVED_ON_OPENAI, _OPENAI, "gpt-5.6-mini", {}, [_earlier_reasoning("Plan.")],
                 id="other_model_gets_text"),
    pytest.param(_SAVED_ON_OPENAI, _OPENROUTER, _MODEL, {}, [_earlier_reasoning("Plan.")], id="other_host_gets_text"),
    pytest.param(_SAVED_ON_OPENAI, _CHATGPT_BY_PROVIDER, _MODEL, {}, [_earlier_reasoning("Plan.")],
                 id="other_provider_gets_text"),
    # Both ways of using the ChatGPT login name the same origin, so the sealed item goes from one to the other.
    pytest.param(_SAVED_ON_CHATGPT, _CHATGPT_BY_AUTH_MODE, _MODEL, {}, [_sealed("Plan.")],
                 id="chatgpt_login_by_auth_mode_reads_the_login_s_own_item"),
    pytest.param(_SAVED_ON_OPENAI, _DASHSCOPE, "qwen4-max", {}, [_readable("Plan.")], id="sealed_or_text_row"),
    pytest.param(_SAVED_ON_OPENAI, _MOONSHOT, "kimi-k3", {}, [_readable("Plan.")], id="text_row"),
    pytest.param(_SAVED_ON_OPENAI, _SELF_HOSTED, _MODEL, {}, [], id="unknown_server"),
    pytest.param(_SAVED_ON_OPENAI, _OPENAI, _MODEL, {"extensions": {"responses": {"reasoning_replay": "off"}}}, [],
                 id="off_switch"),
])
def test_a_sealed_copy_goes_only_to_the_model_that_wrote_it(saved_origin, client, model, fields, sent):
    history = [_reply(_sealed("Plan."), _call(), origin=saved_origin),
               ToolMessage(content="Sunny.", tool_call_id="call_1")]

    items = _reasoning_and_calls(_sent_input(history, {**client}, model=model, **fields))

    assert items[:-1] == sent
    assert items[-1]["call_id"] == "call_1"


@pytest.mark.parametrize(("client", "requested", "answered", "model", "whole"), [
    # Behind a router the model that answered decides, not the name that was asked for.
    pytest.param(_OPENROUTER, "openrouter/auto", "z-ai/glm-5.4", "openrouter/auto", False,
                 id="router_alias_answered_by_another_model"),
    pytest.param(_OPENROUTER, "openrouter/auto", f"openai/{_MODEL}", f"openai/{_MODEL}", True,
                 id="router_alias_then_the_model_that_answered"),
    pytest.param(_OPENROUTER, f"openai/{_MODEL}", "openai/gpt-5-mini", f"openai/{_MODEL}", False,
                 id="fallback_model_answered"),
    # A snapshot date on the answering model's name doesn't make it another model.
    pytest.param(_OPENAI, "gpt-4.1", "gpt-4.1-2025-04-14", "gpt-4.1", True, id="answered_under_a_dated_name"),
    pytest.param(_OPENAI, "gpt-4.1-2025-04-14", "gpt-4.1-2025-04-14", "gpt-4.1-2025-04-14", True,
                 id="dated_name_asked_for"),
    pytest.param(_OPENAI, _MODEL, None, _MODEL, True, id="reply_without_an_answering_model"),
    # A server may answer a model name asked for in capitals in lower case, or the other way round.
    pytest.param(_OPENAI, "GPT-5.6-Luna", _MODEL, "GPT-5.6-Luna", True, id="answered_in_another_case"),
    pytest.param(_OPENAI, "gpt-4.1", "GPT-4.1-2025-04-14", "gpt-4.1", True, id="dated_name_in_another_case"),
    # On OpenRouter a variant such as ":free" names the same model; elsewhere a tag after ":" may not.
    pytest.param(_OPENROUTER, "deepseek/deepseek-v4-flash:free", "deepseek/deepseek-v4-flash",
                 "deepseek/deepseek-v4-flash:free", True, id="openrouter_variant_left_out_of_the_answer"),
    pytest.param(_OPENROUTER, "deepseek/deepseek-v4-flash:free", "deepseek/deepseek-v4-flash:free",
                 "deepseek/deepseek-v4-flash:nitro", True, id="openrouter_variant_changed_since"),
    pytest.param(_OPENROUTER, "deepseek/deepseek-v4-flash:free", "deepseek/deepseek-v4-flash:free",
                 "deepseek/deepseek-v4-pro:free", False, id="openrouter_another_model_with_the_same_variant"),
    pytest.param(_OPENAI, "qwen3:32b", "qwen3:8b", "qwen3:32b", False, id="tag_on_another_row"),
])
def test_a_sealed_copy_goes_only_to_the_model_that_answered(client, requested, answered, model, whole):
    origin = request_origin(_config(client), model=requested)
    history = [_reply(_sealed("Plan."), _call(), origin=origin, answered=answered),
               ToolMessage(content="Sunny.", tool_call_id="call_1")]

    items = _reasoning_and_calls(_sent_input(history, client, model=model))

    assert items[0] == (_sealed("Plan.") if whole else _earlier_reasoning("Plan."))


def test_a_text_row_never_gets_a_sealed_copy_even_from_its_own_model():
    origin = request_origin(_config(_DEEPSEEK), model="deepseek-v4.1-flash")
    history = [_reply(_sealed("Plan."), _call(), origin=origin), ToolMessage(content="Sunny.", tool_call_id="call_1")]

    items = _reasoning_and_calls(_sent_input(history, _DEEPSEEK, model="deepseek-v4.1-flash"))

    assert items[0] == _readable("Plan.")


_DEEPSEEK_ON_OPENROUTER = "deepseek/deepseek-v4-flash"


@pytest.mark.parametrize(("model", "sent"), [
    pytest.param(_DEEPSEEK_ON_OPENROUTER, _readable("Plan."), id="same_model_gets_a_reasoning_item"),
    pytest.param("anthropic/claude-haiku-4.5", _earlier_reasoning("Plan."), id="other_model_gets_text"),
])
def test_openrouter_takes_a_model_s_own_readable_reasoning_back_as_an_item(model, sent):
    """OpenRouter takes earlier items back unchanged; only another model's reasoning goes as marked text."""
    saved = {"type": "reasoning", "id": "rs_1", "summary": [], "content": [{"type": "reasoning_text", "text": "Plan."}]}
    origin = request_origin(_config(_OPENROUTER), model=_DEEPSEEK_ON_OPENROUTER)
    history = [_reply(saved, _call(), origin=origin), ToolMessage(content="Sunny.", tool_call_id="call_1")]

    items = _reasoning_and_calls(_sent_input(history, _OPENROUTER, model=model))

    assert items[0] == sent


_VLLM = {**_SELF_HOSTED, "endpoint_profile": "vllm"}
_SGLANG = {**_SELF_HOSTED, "endpoint_profile": "sglang"}


@pytest.mark.parametrize(("client", "saved", "model", "item_id"), [
    pytest.param(_VLLM, _readable("Plan."), "qwen4-32b", "rs_saved", id="vllm_same_model_keeps_the_saved_id"),
    pytest.param(_VLLM, _readable("Plan."), "qwen4-8b", None, id="vllm_other_model_gets_a_fresh_id"),
    pytest.param(_SGLANG, _sealed("Plan."), "qwen4-8b", None, id="sglang_text_fallback_gets_a_fresh_id"),
])
def test_vllm_and_sglang_get_readable_reasoning_items_with_an_id(client, saved, model, item_id):
    """These servers read ``input`` with OpenAI's types, where a reasoning item's ``id`` is required."""
    origin = request_origin(_config(client), model="qwen4-32b")
    history = [_reply({**saved, "id": "rs_saved"}, _call(), origin=origin),
               ToolMessage(content="Sunny.", tool_call_id="call_1")]

    sent = _reasoning_and_calls(_sent_input(history, client, model=model))[0]

    assert {key: value for key, value in sent.items() if key != "id"} == _readable("Plan.")
    if item_id is not None:
        assert sent["id"] == item_id
    else:
        assert sent["id"].startswith("rs_") and sent["id"] != "rs_saved"


def test_reasoning_with_no_readable_text_is_dropped_where_its_sealed_copy_cannot_go():
    unreadable = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "gAAAA-sealed"}
    history = [_reply(unreadable, _call(), origin=_SAVED_ON_OPENAI),
               ToolMessage(content="Sunny.", tool_call_id="call_1")]

    with patch.object(responses_utils, "logger", MagicMock()) as logger:
        items = _reasoning_and_calls(_sent_input(history, _OPENAI, model="gpt-5.6-mini"))

    assert [item["type"] for item in items] == ["function_call"]
    logger.debug.assert_called()


def test_each_reply_s_reasoning_is_matched_to_that_reply_s_own_tool_calls():
    """Kimi numbers call ids per reply, so two replies both make ``get_weather:0``; each keeps its own reasoning."""
    origin = request_origin(_config(_MOONSHOT), model="kimi-k3")
    history = [
        _reply(_readable("First."), _call("get_weather:0"), origin=origin, call_ids=("get_weather:0",)),
        ToolMessage(content="Sunny.", tool_call_id="get_weather:0"),
        _reply(_readable("Second."), _call("get_weather:0"), origin=origin, call_ids=("get_weather:0",)),
        ToolMessage(content="Rain.", tool_call_id="get_weather:0"),
    ]

    items = _reasoning_and_calls(_sent_input(history, _MOONSHOT, model="kimi-k3"))

    assert [item.get("content", [{}])[0].get("text") or item["type"] for item in items] == [
        "First.", "function_call", "Second.", "function_call"
    ]


def test_reasoning_that_led_to_a_built_in_tool_step_is_dropped_with_a_log():
    """Built-in tool steps aren't sent back, so the reasoning before one isn't carried on to the next item."""
    history = [
        _reply(_sealed("Search first.", item_id="rs_1"), {"type": "web_search_call", "id": "ws_1"},
               _sealed("Then answer.", item_id="rs_2"), {"type": "message", "role": "assistant"},
               origin=_SAVED_ON_OPENAI, content="Sunny.", call_ids=()),
    ]

    with patch.object(responses_utils, "logger", MagicMock()) as logger:
        items = _reasoning_and_calls(_sent_input(history, _OPENAI))

    assert [item.get("id") or item.get("role") for item in items] == ["rs_2", "assistant"]
    assert "built-in tool step" in " ".join(str(call.args) for call in logger.debug.call_args_list)


def test_an_empty_message_is_not_saved_so_its_reasoning_goes_before_the_next_call():
    """Saved, an always-empty message would look like one whose text was removed, and take the reasoning."""
    output = [_sealed("Plan."), {"type": "message", "role": "assistant", "status": "completed",
                                 "content": [{"type": "output_text", "text": ""}]},
              {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "get_weather", "arguments": "{}"}]
    saved = saved_reply_items(output, origin=_SAVED_ON_OPENAI, reasoning_tokens=40)
    reply = AssistantMessage(content="", metadata={"responses_items": saved}, tool_calls=[
        ToolCall(id="call_1", type="function", name="get_weather", arguments="{}", index=0)])

    items = _reasoning_and_calls(_sent_input([reply, ToolMessage(content="Sunny.", tool_call_id="call_1")], _OPENAI))

    assert [item["type"] for item in saved["items"]] == ["reasoning", "function_call"]
    assert [item.get("id") or item["type"] for item in items] == ["rs_1", "function_call"]


def test_reasoning_goes_before_the_text_or_the_call_it_led_to():
    """Saved order ``reasoning, message, reasoning, function_call``: each piece goes before its own item."""
    history = [
        _reply(_sealed("Answer first.", item_id="rs_1"), {"type": "message", "role": "assistant"},
               _sealed("Then call.", item_id="rs_2"), _call(), origin=_SAVED_ON_OPENAI, content="Let me check."),
        ToolMessage(content="Sunny.", tool_call_id="call_1"),
    ]

    items = _reasoning_and_calls(_sent_input(history, _OPENAI))

    assert [item.get("id") or item.get("role") or item["type"] for item in items] == [
        "rs_1", "assistant", "rs_2", "function_call"
    ]


def test_reasoning_before_blank_text_goes_before_the_call_once_the_text_is_cleaned_away():
    """A model that writes only blank text before its call: that text isn't sent, the reasoning still is."""
    history = [
        _reply(_sealed("Plan."), {"type": "message", "role": "assistant"}, _call(), origin=_SAVED_ON_OPENAI,
               content="\n\n"),
        ToolMessage(content="Sunny.", tool_call_id="call_1"),
    ]

    items = _reasoning_and_calls(_sent_input(history, _OPENAI))

    assert [item.get("id") or item.get("role") or item["type"] for item in items] == ["rs_1", "function_call"]


@pytest.mark.parametrize(("history", "reason"), [
    # An extension replaced the reply's tool calls, so the saved call names one the message no longer has.
    pytest.param([_reply(_sealed("Plan."), _call("call_1"), origin=_SAVED_ON_OPENAI, call_ids=("call_9",)),
                  ToolMessage(content="Sunny.", tool_call_id="call_9")], "the message no longer has its tool call",
                 id="tool_call_replaced"),
    pytest.param([_reply(_sealed("Plan."), {"type": "message", "role": "assistant"}, origin=_SAVED_ON_OPENAI,
                         call_ids=())], "the message no longer has its text", id="text_gone"),
    pytest.param([_reply(_sealed("Plan."), origin=_SAVED_ON_OPENAI, call_ids=())], "it led to no text or tool call",
                 id="led_to_nothing"),
    pytest.param([_reply(_sealed("Plan."), _call(), origin=_SAVED_ON_OPENAI, version=2),
                  ToolMessage(content="Sunny.", tool_call_id="call_1")], "of a version agent-core doesn't read",
                 id="unknown_version"),
])
def test_reasoning_whose_text_or_call_is_gone_is_dropped_with_a_log(history, reason):
    with patch.object(responses_utils, "logger", MagicMock()) as logger:
        items = _sent_input(history, _OPENAI)

    assert [item for item in items if item.get("type") == "reasoning"] == []
    logged = " ".join(str(call.args) for call in logger.debug.call_args_list)
    assert reason in logged


def _request_body(client: dict[str, Any], *, model: str = _MODEL, configured: Any = None, client_class=None,
                  **call: Any) -> dict[str, Any]:
    """The body for a "hello" request; ``configured`` is the model config's reasoning, ``call`` the call's settings."""
    fields = {"openai_account_auth_manager": _AccountLogin()} if client_class is OpenAIAccountModelClient else {}
    config = _config(client, **fields, **call.pop("config_fields", {}))
    request = ModelRequestConfig(model=model, reasoning=configured)
    client_object = (client_class or ResponsesModelClient)(request, config)
    return client_object._build_responses_request_body(
        messages="hello", tools=None, temperature=None, top_p=None, model=None, max_tokens=None, stop=None, **call
    )


_HIGH = ReasoningConfig(effort="high")
_ON = ReasoningConfig(mode="enabled")
_INCLUDE = ["reasoning.encrypted_content"]
_SOURCES = "web_search_call.action.sources"


@pytest.mark.parametrize(("client", "model", "configured", "call", "sent", "include"), [
    pytest.param(_OPENAI, _MODEL, _HIGH, {}, {"effort": "high", "summary": "auto", "context": "all_turns"}, _INCLUDE,
                 id="openai_model_that_documents_all_turns"),
    pytest.param(_OPENAI, "gpt-5-mini", _HIGH, {}, {"effort": "high", "summary": "auto"}, _INCLUDE,
                 id="openai_model_without_all_turns"),
    pytest.param(_OPENROUTER, f"openai/{_MODEL}", _HIGH, {}, {"effort": "high", "summary": "auto"}, _INCLUDE,
                 id="openrouter"),
    pytest.param(_OPENAI, _MODEL, ReasoningConfig(mode="disabled"), {}, {"effort": "none"}, None, id="thinking_off"),
    # A reasoning dict in the extra body replaces the planned one whole: the asks follow it.
    pytest.param(_OPENROUTER, f"openai/{_MODEL}", _HIGH, {"extra_body": {"reasoning": {"enabled": False}}},
                 {"enabled": False}, None, id="thinking_off_as_a_raw_dict_in_the_extra_body"),
    pytest.param(_OPENAI, _MODEL, None, {"extra_body": {"reasoning": {"effort": "low"}}},
                 {"effort": "low", "summary": "auto", "context": "all_turns"}, _INCLUDE,
                 id="reasoning_dict_in_the_extra_body"),
    pytest.param(_OPENAI, _MODEL, None, {}, None, None, id="no_reasoning_setting"),
    # Thinking on with the model's own effort is a reasoning request too, however it is said.
    pytest.param(_OPENAI, _MODEL, _ON, {}, {"summary": "auto", "context": "all_turns"}, _INCLUDE,
                 id="thinking_on_without_effort"),
    pytest.param(_OPENROUTER, f"openai/{_MODEL}", None, {"enable_thinking": True}, {"summary": "auto"}, _INCLUDE,
                 id="enable_thinking_switch"),
    pytest.param(_OPENAI, "gpt-5-mini", None, {"thinking": {"type": "enabled"}}, {"summary": "auto"}, _INCLUDE,
                 id="thinking_enabled_switch"),
    pytest.param(_OPENROUTER, f"openai/{_MODEL}", None,
                 {"extra_body": {"chat_template_kwargs": {"enable_thinking": True}}}, {"summary": "auto"}, _INCLUDE,
                 id="chat_template_switch"),
    pytest.param(_DEEPSEEK, "deepseek-flash", _ON, {}, None, None, id="thinking_on_where_the_row_asks_nothing"),
    pytest.param(_OPENAI, _MODEL, None, {"reasoning": {"effort": "high", "summary": "detailed"}},
                 {"effort": "high", "summary": "detailed", "context": "all_turns"}, _INCLUDE, id="caller_summary_wins"),
    # A switch on the call replaces the config's dict whole; the summary asked is this request's own.
    pytest.param(_OPENAI, _MODEL, {"effort": "low", "summary": "detailed"}, {"reasoning_effort": "high"},
                 {"effort": "high", "summary": "auto", "context": "all_turns"}, _INCLUDE,
                 id="call_switch_beats_the_config_summary"),
    pytest.param(_OPENAI, _MODEL, _HIGH, {"include_reasoning_encrypted_content": False},
                 {"effort": "high", "summary": "auto", "context": "all_turns"}, None, id="caller_include_wins"),
    # The caller's own include list joins the ask, unless the caller turned the sealed copy off.
    pytest.param(_OPENROUTER, f"openai/{_MODEL}", _HIGH, {"include": [_SOURCES]}, {"effort": "high", "summary": "auto"},
                 [_SOURCES, *_INCLUDE], id="caller_include_list_joins_the_ask"),
    pytest.param(_OPENAI, _MODEL, _HIGH, {"include": (_SOURCES,)}, {"effort": "high", "summary": "auto",
                 "context": "all_turns"}, [_SOURCES, *_INCLUDE], id="caller_include_tuple_joins_the_ask_as_a_list"),
    pytest.param(_OPENAI, _MODEL, _HIGH, {"include": [_SOURCES], "include_reasoning_encrypted_content": False},
                 {"effort": "high", "summary": "auto", "context": "all_turns"}, [_SOURCES],
                 id="caller_include_list_with_the_sealed_copy_off"),
    pytest.param(_OPENAI, _MODEL, None, {"include": [_SOURCES]}, None, [_SOURCES],
                 id="caller_include_list_no_reasoning"),
    pytest.param(_OPENAI, _MODEL, _HIGH, {"config_fields": {"extensions": {"responses": {"reasoning_replay": "off"}}}},
                 {"effort": "high"}, None, id="off_switch"),
    pytest.param(_SELF_HOSTED, _MODEL, _HIGH, {}, {"effort": "high"}, None, id="unknown_server"),
])
def test_a_reasoning_request_asks_for_what_later_turns_send_back(client, model, configured, call, sent, include):
    body = _request_body(client, model=model, configured=configured, **call)

    assert body.get("reasoning") == sent
    assert body.get("include") == include


def test_the_chatgpt_login_asks_for_a_summary_with_an_explicit_effort_too():
    """Its default already asks; an explicit effort used to drop the summary, unlike the API-key client."""
    for client in (_CHATGPT_BY_PROVIDER, _CHATGPT_BY_AUTH_MODE):
        explicit = _request_body(client, configured=_HIGH, client_class=OpenAIAccountModelClient)
        default = _request_body(client, client_class=OpenAIAccountModelClient)

        enabled = _request_body(client, configured=_ON, client_class=OpenAIAccountModelClient)

        assert explicit["reasoning"] == {"effort": "high", "summary": "auto"}
        assert default["reasoning"] == {"effort": "medium", "summary": "auto"}
        # Thinking on with no effort keeps the summary the login asks for by default.
        assert enabled["reasoning"] == {"summary": "auto"}
        assert explicit["include"] == default["include"] == enabled["include"] == _INCLUDE


_LOGIN = {**_CHATGPT_BY_PROVIDER, "openai_account_auth_manager": _AccountLogin()}
_BOTH_CLIENTS = [pytest.param(_OPENAI, id="api_key"), pytest.param(_LOGIN, id="chatgpt_login")]
_BOTH_PATHS = [pytest.param(False, id="invoke"), pytest.param(True, id="stream")]
_SUMMARY_REFUSAL = "Your organization must be verified to generate reasoning summaries."


async def _answer(target: Any, messages: Any, *, stream: bool, **kwargs: Any) -> Any:
    """One call through a ``Model`` or its client, by invoke or by stream (the chunks added up)."""
    if not stream:
        return await target.invoke(messages, **kwargs)
    reply = None
    async for chunk in target.stream(messages, **kwargs):
        reply = chunk if reply is None else reply + chunk
    return reply


class _Traces:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def record(self, **data: Any) -> None:
        self.frames.append(data)

    def request_body(self) -> dict[str, Any]:
        return next(data["llm_params"] for data in self.frames if "llm_params" in data)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", _BOTH_PATHS)
@pytest.mark.parametrize("client", _BOTH_CLIENTS)
@pytest.mark.parametrize("field", ["encrypted_content", "signature"])
async def test_trace_frames_record_the_request_body_without_sealed_copies(fake_model_server, field, client, stream):
    """OpenRouter keeps some models' sealed copy in ``signature``; neither field reaches a trace whole."""
    reasoning = {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "Plan."}],
                 field: "gAAAA-sealed"}
    history = [_reply(reasoning, _call(), origin=request_origin(_config(client), model=_MODEL)),
               ToolMessage(content="Sunny.", tool_call_id="call_1")]
    model = Model(_config(client), ModelRequestConfig(model=_MODEL))
    traces = _Traces()

    await _answer(model._client, [UserMessage(content="Weather?"), *history], stream=stream,
                  tracer_record_data=traces.record)

    sent = fake_model_server.requests[0].body["input"]
    recorded = traces.request_body()["input"]
    assert [item.get(field) for item in sent if item.get("type") == "reasoning"] == ["gAAAA-sealed"]
    assert [item.get(field) for item in recorded if item.get("type") == "reasoning"] == ["<12 characters left out>"]
    assert history[0].metadata["responses_items"]["items"][0][field] == "gAAAA-sealed"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", _BOTH_PATHS)
@pytest.mark.parametrize("client", _BOTH_CLIENTS)
async def test_trace_frames_record_the_body_with_remembered_refusals_applied(fake_model_server, client, stream):
    """Once a refused summary is remembered, the trace shows the request without it, as it is sent."""
    fake_model_server.add_error(400, _SUMMARY_REFUSAL)
    model = Model(_config(client), ModelRequestConfig(model=_MODEL, reasoning=_HIGH))
    await _answer(model._client, "hello", stream=stream)
    traces = _Traces()

    await _answer(model._client, "hello", stream=stream, tracer_record_data=traces.record)

    assert "summary" not in fake_model_server.requests[-1].body["reasoning"]
    assert traces.request_body()["reasoning"] == fake_model_server.requests[-1].body["reasoning"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", _BOTH_PATHS)
@pytest.mark.parametrize("client", _BOTH_CLIENTS)
@pytest.mark.parametrize("refusal", [
    pytest.param({"message": _SUMMARY_REFUSAL}, id="text"),
    pytest.param({"message": "Organization not verified.", "param": "reasoning.summary"}, id="param"),
    # A router passes the provider's error on wrapped, without a param.
    pytest.param({"message": "Provider returned error: Unsupported parameter: 'reasoning.summary'."},
                 id="wrapped_text"),
])
async def test_a_refused_summary_is_retried_without_it_and_left_out_for_that_model_after(
    fake_model_server, refusal, client, stream
):
    """OpenAI refuses summaries until the organisation is verified; the answer must still come."""
    fake_model_server.add_error(400, **refusal)
    fake_model_server.add_reply(text="First.")
    fake_model_server.add_reply(text="Second.")
    model = Model(_config(client), ModelRequestConfig(model=_MODEL, reasoning=_HIGH))

    answers = [(await _answer(model, "hello", stream=stream)).content for _ in range(2)]

    assert answers == ["First.", "Second."]
    sent = [request.body["reasoning"] for request in fake_model_server.requests]
    assert [reasoning.get("summary") for reasoning in sent] == ["auto", None, None]
    assert {reasoning["effort"] for reasoning in sent} == {"high"}


@pytest.mark.asyncio
async def test_a_refused_summary_that_was_all_the_reasoning_leaves_no_empty_reasoning(fake_model_server):
    """Thinking on with no effort sends only the summary; without it the request goes as before, with no ``{}``."""
    fake_model_server.add_error(400, _SUMMARY_REFUSAL)
    model = Model(_config(_OPENROUTER), ModelRequestConfig(model=f"openai/{_MODEL}", reasoning=_ON))

    await model.invoke("hello")

    assert [request.body.get("reasoning") for request in fake_model_server.requests] == [{"summary": "auto"}, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("client", _BOTH_CLIENTS)
async def test_a_summary_the_caller_set_is_sent_as_given_even_when_refused(fake_model_server, client):
    """Only a summary agent-core added is retried or left out; the caller's own value fails as before."""
    fake_model_server.add_error(400, _SUMMARY_REFUSAL)
    fake_model_server.add_reply(text="First.")
    fake_model_server.add_error(400, "Invalid value: 'concise'.", param="reasoning.summary")
    model = Model(_config(client), ModelRequestConfig(model=_MODEL, reasoning=_HIGH))
    await model.invoke("hello")

    with pytest.raises(BaseError, match="concise"):
        await model.invoke("hello", reasoning={"effort": "high", "summary": "concise"})

    # The refusal of agent-core's summary is remembered, but the caller's value still went out, once.
    assert [request.body["reasoning"].get("summary") for request in fake_model_server.requests] == [
        "auto", None, "concise"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("client", _BOTH_CLIENTS)
async def test_a_caller_summary_left_after_a_refused_thinking_off_still_fails_as_given(fake_model_server, client):
    """The thinking-off retry rebuilds ``reasoning``; the caller's summary in it stays theirs and is not retried."""
    fake_model_server.add_error(400, "Unsupported value: 'none' is not supported with this model.",
                                param="reasoning.effort", code="unsupported_value")
    fake_model_server.add_error(400, "Invalid value: 'concise'.", param="reasoning.summary")
    model = Model(_config(client), ModelRequestConfig(model=_MODEL))

    with pytest.raises(BaseError, match="concise"):
        await model.invoke("hello", reasoning={"effort": "none", "summary": "concise"})

    assert [request.body.get("reasoning") for request in fake_model_server.requests] == [
        {"effort": "none", "summary": "concise"}, {"summary": "concise"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("client", _BOTH_CLIENTS)
async def test_a_refusal_whose_param_names_another_field_is_not_a_summary_refusal(fake_model_server, client):
    """``param`` decides: an error about the effort that also speaks of summaries fails as given."""
    fake_model_server.add_error(400, "This reasoning.effort value can't be used with a reasoning summary.",
                                param="reasoning.effort")
    model = Model(_config(client), ModelRequestConfig(model=_MODEL, reasoning=_HIGH))

    with pytest.raises(BaseError, match="reasoning.effort value"):
        await model.invoke("hello")

    assert len(fake_model_server.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("refusals", "first_call"), [
    pytest.param(("top_p", "summary"), [(True, True), (False, True), (False, False)], id="top_p_first"),
    pytest.param(("summary", "top_p"), [(True, True), (True, False), (False, False)], id="summary_first"),
])
async def test_a_model_refusing_top_p_and_the_summary_settles_to_one_request(fake_model_server, refusals, first_call):
    """Both refusals are remembered with the request that worked, so the next call takes one request."""
    errors = {"top_p": "Unsupported parameter: 'top_p' is not supported with this model.",
              "summary": "Your organization must be verified to generate reasoning summaries."}
    for name in refusals:
        fake_model_server.add_error(400, errors[name])
    fake_model_server.add_reply(text="First.")
    fake_model_server.add_reply(text="Second.")
    model = Model(_config(_OPENAI), ModelRequestConfig(model=_MODEL, top_p=0.9, reasoning=_HIGH))

    await model.invoke("hello")
    await model.invoke("hello")

    sent = [("top_p" in request.body, "summary" in request.body["reasoning"]) for request in fake_model_server.requests]
    assert sent == [*first_call, (False, False)]


class _WrappingTransport:
    """A custom transport written before the summary retry existed: it wraps the built one, with the old keywords."""

    def __init__(self, inner: Any, used: list[str]) -> None:
        self._inner = inner
        self._used = used

    async def create_response(self, *, body, access_token, model_name=None, session_id=None, extra_headers=None,
                              reply_origin=None):
        self._used.append("create_response")
        return await self._inner.create_response(
            body=body, access_token=access_token, model_name=model_name, session_id=session_id,
            extra_headers=extra_headers, reply_origin=reply_origin,
        )

    async def stream_response(self, *, body, access_token, model_name=None, session_id=None, extra_headers=None,
                              reply_origin=None):
        self._used.append("stream_response")
        async for chunk in self._inner.stream_response(
            body=body, access_token=access_token, model_name=model_name, session_id=session_id,
            extra_headers=extra_headers, reply_origin=reply_origin,
        ):
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


class _CallOverrides:
    """``_create_response`` and ``_stream_response`` overrides written before the summary retry existed."""

    async def _create_response(self, *, body, timeout, session_id, extra_headers):
        self.used.append("_create_response")
        return await super()._create_response(
            body=body, timeout=timeout, session_id=session_id, extra_headers=extra_headers
        )

    async def _stream_response(self, *, body, timeout, session_id, extra_headers):
        self.used.append("_stream_response")
        async for chunk in super()._stream_response(
            body=body, timeout=timeout, session_id=session_id, extra_headers=extra_headers
        ):
            yield chunk


class _TransportOverride:
    """A client that sends through a custom transport (see ``_WrappingTransport``)."""

    def _make_responses_transport(self, *, timeout):
        return _WrappingTransport(super()._make_responses_transport(timeout=timeout), self.used)


class _BuilderOverride:
    """A ``_build_responses_request_body`` override from before the summary retry; it rebuilds ``reasoning``."""

    def _build_responses_request_body(self, *, messages, tools, temperature, top_p, model, max_tokens, stop, **kwargs):
        self.used.append("_build_responses_request_body")
        body = super()._build_responses_request_body(
            messages=messages, tools=tools, temperature=temperature, top_p=top_p, model=model, max_tokens=max_tokens,
            stop=stop, **kwargs,
        )
        body["reasoning"] = dict(body["reasoning"])
        return body


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", _BOTH_PATHS)
@pytest.mark.parametrize("client", _BOTH_CLIENTS)
@pytest.mark.parametrize(("customisation", "used"), [
    pytest.param(_CallOverrides, ("_create_response", "_stream_response"), id="call_overrides"),
    pytest.param(_TransportOverride, ("create_response", "stream_response"), id="custom_transport"),
    pytest.param(_BuilderOverride, ("_build_responses_request_body",) * 2, id="builder_override"),
])
async def test_clients_customised_before_the_summary_retry_existed_still_work(
    fake_model_server, customisation, used, client, stream
):
    """Customisations from before the retry get no new keyword, are still used, and the added summary still retries."""
    fake_model_server.add_error(400, _SUMMARY_REFUSAL)
    fake_model_server.add_reply(text="Sunny.")
    client_class = OpenAIAccountModelClient if client is _LOGIN else ResponsesModelClient
    customised = type("CustomisedClient", (customisation, client_class), {})(
        ModelRequestConfig(model=_MODEL, reasoning=_HIGH), _config(client)
    )
    customised.used = []

    reply = await _answer(customised, "hello", stream=stream)

    assert reply.content == "Sunny."
    assert customised.used == [used[int(stream)]]
    assert [request.body["reasoning"].get("summary") for request in fake_model_server.requests] == ["auto", None]
