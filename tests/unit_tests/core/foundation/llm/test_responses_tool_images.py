# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tool images go inside their call's ``function_call_output`` where the rules row or the option says so."""

from __future__ import annotations

import base64
import io
import threading
from typing import Any

import pytest
from PIL import Image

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
from openjiuwen.core.foundation.llm.utils import image_fit
from openjiuwen.core.foundation.llm.utils.request_parameter_fallback import RequestParameterFallback
from openjiuwen.core.foundation.llm.utils.responses_plan import resolve_request_plan
from openjiuwen.core.foundation.tool.attachments import make_tool_image
from openjiuwen.core.foundation.llm.utils.responses_utils import build_request_body
from tests.unit_tests.fixtures.fake_llm_servers import fake_model_server  # noqa: F401  (a fixture)


def _png() -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 16), (10, 120, 200)).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


_PNG = _png()
_LABEL = "Image loaded from tool: camera.png"
_CALL = ToolCall(id="call_1", type="function", name="take_picture", arguments="{}")
# The picture message as ReActAgent stores it after the tool message.
_PICTURES = UserMessage(
    content=[{"type": "text", "text": _LABEL}, {"type": "image_url", "image_url": {"url": _PNG}}],
    metadata={OPENJIUWEN_TOOL_IMAGE_CALL_IDS_METADATA: {"1": "call_1"}},
)
_INSIDE = [
    {"type": "function_call_output", "call_id": "call_1", "output": [
        {"type": "input_text", "text": "Picture taken."},
        {"type": "input_text", "text": _LABEL},
        {"type": "input_image", "image_url": _PNG},
    ]},
]
_SEPARATE = [
    {"type": "function_call_output", "call_id": "call_1", "output": "Picture taken."},
    {"role": "user", "content": [{"type": "input_text", "text": _LABEL}, {"type": "input_image", "image_url": _PNG}]},
]

_ROWS = {
    "openai": {"client_provider": "OpenAI", "api_base": "https://api.openai.com/v1"},
    "chatgpt": {"client_provider": "OpenAIAccount", "api_base": "https://chatgpt.com/backend-api/codex"},
    "zhipu": {"client_provider": "OpenAI", "endpoint_profile": "zhipu", "api_base": "https://open.bigmodel.cn/api/v4"},
    "default": {"client_provider": "OpenAI", "api_base": "https://api.example.test/v1"},
}


def _input(row: str, messages: list, placement: str = "auto") -> list[dict[str, Any]]:
    config = ModelClientConfig(
        api_key="sk-test",
        api_mode="responses",
        extensions={"responses": {"tool_image_placement": placement}},
        **_ROWS[row],
    )
    body = build_request_body(model="gpt-test", messages=messages, plan=resolve_request_plan(config, model="gpt-test"))
    return [item for item in body["input"] if item.get("type") != "function_call"]


@pytest.mark.parametrize(
    ("row", "placement", "expected"),
    [
        ("openai", "auto", _INSIDE),
        ("chatgpt", "auto", _INSIDE),
        ("zhipu", "auto", _SEPARATE),
        ("default", "auto", _SEPARATE),
        ("zhipu", "inside", _INSIDE),
        ("openai", "separate", _SEPARATE),
    ],
)
def test_tool_images_go_inside_their_call_output_where_the_rules_allow_it(row, placement, expected):
    messages = [
        UserMessage(content="Take a picture."),
        AssistantMessage(content="", tool_calls=[_CALL]),
        ToolMessage(content="Picture taken.", tool_call_id="call_1"),
        _PICTURES,
    ]

    assert _input(row, messages, placement)[1:] == expected


@pytest.mark.parametrize(
    "part",
    [
        pytest.param(make_tool_image(_PNG), id="tool-helper"),
        pytest.param(
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _PNG.partition(",")[2]}},
            id="base64-source",
        ),
        pytest.param({"type": "image", "source": {"type": "url", "url": _PNG}}, id="url-source"),
    ],
)
def test_native_tool_image_reaches_its_call_output(part):
    pictures = _PICTURES.model_copy(update={"content": [_PICTURES.content[0], part]})
    assert _input("openai", [*_HISTORY[:-1], pictures])[1:] == _INSIDE


@pytest.mark.parametrize("row", ["openai", "chatgpt"])
@pytest.mark.parametrize("native", [False, True])
def test_openai_rows_shrink_a_tool_image_to_a_1750_side(row, native):
    buffer = io.BytesIO()
    Image.new("RGB", (3000, 1000), (10, 120, 200)).save(buffer, format="PNG")
    url = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    wide = make_tool_image(url) if native else {"type": "image_url", "image_url": {"url": url}}
    messages = [
        UserMessage(content="Take a picture."),
        AssistantMessage(content="", tool_calls=[_CALL]),
        ToolMessage(content="Picture taken.", tool_call_id="call_1"),
        _PICTURES.model_copy(update={"content": [_PICTURES.content[0], wide]}),
    ]

    sent = _input(row, messages)[1]["output"][-1]["image_url"]

    assert Image.open(io.BytesIO(base64.b64decode(sent.partition(",")[2]))).size == (1750, 583)


@pytest.mark.parametrize(
    "messages",
    [
        pytest.param([UserMessage(content="Take a picture."), _PICTURES], id="call_trimmed_from_the_window"),
        pytest.param(
            [
                AssistantMessage(content="", tool_calls=[_CALL]),
                ToolMessage(content="Picture taken.", tool_call_id="call_1"),
                UserMessage(content=_PICTURES.content),
            ],
            id="saved_before_the_call_ids",
        ),
    ],
)
def test_an_image_without_its_call_in_the_request_stays_in_a_user_message(messages):
    pictures = {"role": "user", "content": [
        {"type": "input_text", "text": _LABEL}, {"type": "input_image", "image_url": _PNG},
    ]}

    assert _input("openai", messages)[-1] == pictures


# OpenAI's wording for a value of the wrong type; no provider was seen refusing the list layout.
_LAYOUT_REFUSAL = "Invalid type for 'input[3].output': expected a string, but got an array instead."
_HISTORY = [
    UserMessage(content="Take a picture."),
    AssistantMessage(content="", tool_calls=[_CALL]),
    ToolMessage(content="Picture taken.", tool_call_id="call_1"),
    _PICTURES,
]


class _FakeOpenAIAccountAuthManager:
    """Stands in for the ChatGPT-login token store."""

    def resolve_access_token(self, *, force_refresh: bool = False) -> str:
        return "fake-access-token"


def _model(client: str) -> Model:
    if client == "chatgpt_login":
        config = ModelClientConfig(
            client_provider="OpenAIAccount",
            api_key="",
            api_base=DEFAULT_OPENAI_ACCOUNT_BASE_URL,
            verify_ssl=False,
            openai_account_auth_manager=_FakeOpenAIAccountAuthManager(),
        )
    else:
        config = ModelClientConfig(
            client_provider="OpenAI",
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            api_mode="responses",
            verify_ssl=False,
        )
    return Model(config, ModelRequestConfig(model="gpt-test"))


def _layout(body: dict[str, Any]) -> str:
    outputs = [item for item in body["input"] if item.get("type") == "function_call_output"]
    return "inside" if any(isinstance(item["output"], list) for item in outputs) else "separate"


def test_retry_keeps_tool_text_when_the_image_has_no_label():
    image = {"type": "input_image", "image_url": _PNG}
    output = [{"type": "input_text", "text": "Picture taken."}, image]
    item = {"type": "function_call_output", "call_id": "call_1", "output": output}

    retry = RequestParameterFallback._with_tool_images_separate({"input": [item]})

    assert retry["input"] == [
        {"type": "function_call_output", "call_id": "call_1", "output": "Picture taken."},
        {"role": "user", "content": [image]},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("client", ["api_key", "chatgpt_login"])
async def test_refused_inside_layout_is_retried_once_with_a_separate_message(fake_model_server, client):
    model = _model(client)
    fake_model_server.add_error(400, _LAYOUT_REFUSAL)
    fake_model_server.add_reply(text="A cat.")
    fake_model_server.add_reply(text="Still a cat.")

    first = await model.invoke(_HISTORY)
    second = await model.invoke(_HISTORY)

    assert (first.content, second.content) == ("A cat.", "Still a cat.")
    bodies = [request.body for request in fake_model_server.requests]
    assert [_layout(body) for body in bodies] == ["inside", "separate", "separate"]
    assert bodies[1]["input"][-2:] == bodies[2]["input"][-2:] == _SEPARATE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "message"),
    [
        pytest.param(404, "No endpoints found that support image input", id="openrouter_text_only_model"),
        pytest.param(400, 'image format ".bmp" not allowed', id="minimax_bmp"),
        pytest.param(
            400,
            "Invalid 'input[3].output': string too long. Expected a string with maximum length 10485760, "
            "but got a string with length 10485761 instead.",
            id="openai_string_too_long",
        ),
        pytest.param(400, "Invalid 'input[2].output[1]': image data must be a base64 string.", id="image_in_output"),
    ],
)
async def test_refusals_the_other_layout_cannot_fix_are_not_retried(fake_model_server, status, message):
    fake_model_server.add_error(status, message)

    with pytest.raises(BaseError) as refused:
        await _model("api_key").invoke(_HISTORY)

    assert message in str(refused.value)
    assert len(fake_model_server.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("client", ["api_key", "chatgpt_login"])
async def test_a_caller_summary_keeps_its_mark_through_the_layout_retry(fake_model_server, client):
    """The layout retry copies the body without rebuilding ``reasoning``, so the caller's summary stays theirs."""
    fake_model_server.add_error(400, _LAYOUT_REFUSAL)
    fake_model_server.add_error(400, "Invalid value: 'concise'.", param="reasoning.summary")

    with pytest.raises(BaseError, match="concise"):
        await _model(client).invoke(_HISTORY, reasoning={"effort": "high", "summary": "concise"})

    bodies = [request.body for request in fake_model_server.requests]
    assert [_layout(body) for body in bodies] == ["inside", "separate"]
    assert [body["reasoning"].get("summary") for body in bodies] == ["concise", "concise"]


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["invoke", "stream"])
async def test_tool_images_are_fitted_off_the_event_loop(fake_model_server, monkeypatch, call):
    image_fit._clear_cache()
    threads = []
    fit = image_fit._fit
    monkeypatch.setattr(image_fit, "_fit", lambda *args: threads.append(threading.get_ident()) or fit(*args))
    fake_model_server.add_reply(text="A cat.")
    model = _model("api_key")

    if call == "invoke":
        await model.invoke(_HISTORY)
    else:
        [chunk async for chunk in model.stream(_HISTORY)]

    assert threads, "the tool image was fitted"
    assert threading.get_ident() not in threads, "fitting ran on the event loop"


@pytest.mark.asyncio
async def test_a_request_without_tool_images_is_built_on_the_event_loop(fake_model_server, monkeypatch):
    model = _model("api_key")
    threads = []
    build = model._client._build_responses_request_body

    def recorded(**kwargs):
        threads.append(threading.get_ident())
        return build(**kwargs)

    monkeypatch.setattr(model._client, "_build_responses_request_body", recorded)
    fake_model_server.add_reply(text="Hello.")

    await model.invoke("Hello.")

    assert threads == [threading.get_ident()]
