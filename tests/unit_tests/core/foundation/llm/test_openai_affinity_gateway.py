# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import (
    OpenAIModelClient,
    _chat_completions_url,
    _format_exception_detail,
    _parse_gateway_stream_line,
    _should_omit_authorization,
)
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.schema.config import LLMAuthMode, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.utils.openai_urls import normalize_openai_base_url
from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport


class _Obj:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def _affinity_client(api_base: str = "https://example.test") -> OpenAIModelClient:
    return OpenAIModelClient(
        ModelRequestConfig(model="qwen"),
        ModelClientConfig(
            client_provider="OpenAI",
            api_base=api_base,
            auth_mode=LLMAuthMode.CustomHeaders,
            extensions={"kv_cache": {"mode": "affinity"}},
            verify_ssl=False,
        ),
    )


@pytest.mark.parametrize(
    ("api_base", "expected"),
    [
        ("http://host:8000", "http://host:8000"),
        ("http://host:8000/v1", "http://host:8000/v1"),
        ("http://host:8000/v1/", "http://host:8000/v1"),
        ("http://host:8000/v1/chat/completions", "http://host:8000/v1"),
        ("http://host:8000/chat/completions", "http://host:8000"),
        ("https://gw.internal/llm", "https://gw.internal/llm"),
        ("https://host/v1/infers/xxx", "https://host/v1/infers/xxx"),
        ("https://host/v2", "https://host/v2"),
    ],
)
def test_normalize_openai_base_url(api_base, expected):
    assert normalize_openai_base_url(api_base) == expected
    assert _chat_completions_url(api_base) == f"{expected}/chat/completions"


def test_custom_headers_without_key_omits_authorization():
    config = ModelClientConfig(
        client_provider="OpenAI",
        api_base="https://example.test",
        auth_mode=LLMAuthMode.CustomHeaders,
        verify_ssl=False,
    )
    assert _should_omit_authorization(config) is True
    assert OpenAIModelClient(ModelRequestConfig(model="qwen"), config)._resolved_api_key() == "EMPTY"


def test_connection_key_encodes_omit_in_api_key_slot():
    omit_cfg = ModelClientConfig(
        client_provider="OpenAI",
        api_base="https://example.test/v1",
        auth_mode=LLMAuthMode.CustomHeaders,
        verify_ssl=False,
    )
    none_auth_cfg = ModelClientConfig(
        client_provider="OpenAI",
        api_base="https://example.test/v1",
        auth_mode=LLMAuthMode.NoneAuth,
        verify_ssl=False,
    )
    literal_empty_cfg = ModelClientConfig(
        client_provider="OpenAI",
        api_base="https://example.test/v1",
        api_key="EMPTY",
        auth_mode=LLMAuthMode.CustomHeaders,
        verify_ssl=False,
    )
    omit_key = OpenAIModelClient.connection_key(omit_cfg)
    assert omit_key == OpenAIModelClient.connection_key(none_auth_cfg)
    assert omit_key != OpenAIModelClient.connection_key(literal_empty_cfg)
    assert omit_key[0] is None
    assert len(omit_key) == 4


def test_none_auth_omits_authorization():
    config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile="ollama",
        api_base="http://localhost:11434/v1",
        auth_mode=LLMAuthMode.NoneAuth,
        verify_ssl=False,
    )
    assert _should_omit_authorization(config) is True


def test_affinity_headers_omit_authorization_when_key_empty():
    headers = _affinity_client()._affinity_http_headers(stream=True)
    assert "Authorization" not in headers
    assert headers["Accept"] == "text/event-stream"


def test_format_exception_detail_includes_type_when_message_empty():
    assert _format_exception_detail(TimeoutError()) == "TimeoutError"
    assert _format_exception_detail(TimeoutError("late")) == "TimeoutError: late"


def test_session_manage_request_omits_max_tokens():
    client = _affinity_client()
    params = client._build_request_params(
        messages=[{"role": "user", "content": "hello"}],
        tools=None,
        temperature=None,
        top_p=None,
        model=None,
        stop=None,
        max_tokens=512,
        stream=False,
        session_id="sess",
        parent_session_id="parent",
        kv_action="evict",
        target="session",
        manage_request=True,
    )
    assert "max_tokens" not in params
    assert params["messages"] == []


def test_normal_affinity_request_keeps_explicit_max_tokens():
    client = _affinity_client()
    params = client._build_request_params(
        messages=[{"role": "user", "content": "hello"}],
        tools=None,
        temperature=None,
        top_p=None,
        model=None,
        stop=None,
        max_tokens=512,
        stream=True,
        session_id="sess",
        parent_session_id="parent",
        turn_num=3,
    )
    assert params["max_tokens"] == 512
    assert params["agent_hint"] == {
        "session_id": "sess",
        "parent_session_id": "parent",
        "turn_num": 3,
    }


def test_agent_hint_request_snapshot_matches_wire_shape_without_prompt_payloads():
    client = _affinity_client()
    snapshot = client._agent_hint_request_snapshot({
        "model": "qwen",
        "messages": [{"role": "user", "content": "large prompt"}],
        "tools": [{"type": "function"}],
        "stream": True,
        "extra_body": {
            "agent_hint": {
                "session_id": "sess",
                "context_management": {
                    "manage_request": True,
                    "edits": [{"type": "offload", "target": "messages"}],
                },
            },
        },
    })

    assert snapshot == {
        "model": "qwen",
        "stream": True,
        "agent_hint": {
            "session_id": "sess",
            "context_management": {
                "manage_request": True,
                "edits": [{"type": "offload", "target": "messages"}],
            },
        },
    }


def test_affinity_invoke_kwargs_keep_explicit_turn_num():
    client = _affinity_client()

    kwargs = client.build_kv_cache_affinity_invoke_kwargs(
        session_id="sess",
        parent_session_id="parent",
        turn_num=4,
        enable_kv_cache_affinity=True,
    )

    assert kwargs == {
        "session_id": "sess",
        "parent_session_id": "parent",
        "turn_num": 4,
    }


@pytest.mark.parametrize("turn_num", [0, -1, True, "3"])
def test_invalid_turn_num_is_ignored_without_blocking_inference(turn_num):
    client = _affinity_client()

    params = client._build_request_params(
        messages="hello",
        tools=None,
        temperature=None,
        top_p=None,
        model="test-model",
        stop=None,
        max_tokens=None,
        stream=False,
        session_id="sess",
        parent_session_id="parent",
        turn_num=turn_num,
    )

    assert params["agent_hint"] == {
        "session_id": "sess",
        "parent_session_id": "parent",
    }


def test_invalid_normal_affinity_hint_is_omitted_without_blocking_inference():
    client = _affinity_client()

    params = client._build_request_params(
        messages="hello",
        tools=None,
        temperature=None,
        top_p=None,
        model="test-model",
        stop=None,
        max_tokens=None,
        stream=False,
        session_id="sess",
        parent_session_id="parent",
        manage_request=True,
    )

    assert "agent_hint" not in params


def test_missing_session_id_disables_affinity_without_blocking_inference():
    client = _affinity_client()

    result = client.build_kv_cache_affinity_invoke_kwargs(
        enable_kv_cache_affinity=True,
    )

    assert result == {}


@pytest.mark.asyncio
async def test_invalid_management_action_returns_false_without_http_request():
    client = _affinity_client()
    model = object.__new__(Model)
    model._client = client
    sdk_client = AsyncMock()

    with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
        result = await model.evict_kvc(
            session_id="sess",
            parent_session_id="parent",
            target="invalid-target",
        )

    assert result is False
    sdk_client.chat.completions.create.assert_not_called()


@pytest.mark.asyncio
async def test_management_http_failure_returns_false():
    client = _affinity_client()
    model = object.__new__(Model)
    model._client = client
    sdk_client = AsyncMock()
    sdk_client.chat.completions.create = AsyncMock(side_effect=RuntimeError("provider unavailable"))

    with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
        result = await model.prefetch_kvc(
            session_id="sess",
            parent_session_id="parent",
        )

    assert result is False


@pytest.mark.asyncio
async def test_model_kvc_api_contains_client_failure():
    model = object.__new__(Model)
    model._client = AsyncMock()
    model._client.evict_kvc = AsyncMock(side_effect=RuntimeError("client failure"))

    result = await model.evict_kvc(session_id="sess", parent_session_id="parent")

    assert result is False


@pytest.mark.asyncio
async def test_model_kvc_api_does_not_swallow_task_cancellation():
    model = object.__new__(Model)
    model._client = AsyncMock()
    model._client.evict_kvc = AsyncMock(side_effect=asyncio.CancelledError)

    with pytest.raises(asyncio.CancelledError):
        await model.evict_kvc(session_id="sess", parent_session_id="parent")


def test_model_affinity_hint_builder_contains_client_failure():
    model = object.__new__(Model)
    model._client = AsyncMock()
    model._client.build_kv_cache_affinity_invoke_kwargs = MagicMock(
        side_effect=RuntimeError("invalid affinity metadata")
    )

    result = model.build_kv_cache_affinity_invoke_kwargs(
        session_id="sess",
        parent_session_id="parent",
        enable_kv_cache_affinity=True,
    )

    assert result == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["evict_kvc", "offload_kvc", "prefetch_kvc"])
async def test_session_affinity_action_builds_one_messages_argument(action):
    client = _affinity_client()
    model = object.__new__(Model)
    model._client = client
    sdk_client = AsyncMock()
    sdk_client.chat.completions.create = AsyncMock(return_value=_Obj(
        agent_hint_response={
            "edit_results": [{
                "type": action.removesuffix("_kvc"),
                "op_status": True,
                "fail_reason": "",
            }],
        },
    ))

    with (
        patch.object(client, "_create_async_openai_client", return_value=sdk_client),
        patch.object(client, "_record_agent_hint_request_dispatch", new_callable=AsyncMock) as dispatch,
        patch.object(client, "_record_agent_hint_request_completion", new_callable=AsyncMock) as completion,
    ):
        dispatch.return_value = "dispatch-1"
        result = await getattr(model, action)(
            session_id="child",
            parent_session_id="parent",
            turn_num=5,
            messages=None,
            tools=None,
        )

    assert result is True
    dispatch.assert_awaited_once()
    completion.assert_awaited_once_with(
        "dispatch-1",
        op_status=True,
        fail_reason=None,
    )
    sent = sdk_client.chat.completions.create.call_args.kwargs
    assert sent["messages"] == []
    assert sent["extra_body"]["agent_hint"] == {
        "session_id": "child",
        "parent_session_id": "parent",
        "turn_num": 5,
        "context_management": {
            "edits": [{"type": action.removesuffix("_kvc"), "target": "session"}],
            "manage_request": True,
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected_reason"),
    [
        (
            _Obj(agent_hint_response={
                "edit_results": [{
                    "type": "prefetch",
                    "op_status": False,
                    "fail_reason": "cache not found",
                }],
            }),
            "cache not found",
        ),
        (_Obj(), "missing agent_hint_response"),
    ],
)
async def test_affinity_management_requires_successful_agent_hint_result(
        response,
        expected_reason,
):
    client = _affinity_client()
    sdk_client = AsyncMock()
    sdk_client.chat.completions.create = AsyncMock(return_value=response)

    with (
        patch.object(client, "_create_async_openai_client", return_value=sdk_client),
        patch.object(
            client,
            "_record_agent_hint_request_dispatch",
            new_callable=AsyncMock,
            return_value="dispatch-1",
        ),
        patch.object(client, "_record_agent_hint_request_completion", new_callable=AsyncMock) as completion,
    ):
        result = await client.prefetch_kvc(session_id="child")

    assert result is False
    completion.assert_awaited_once_with(
        "dispatch-1",
        op_status=False,
        fail_reason=expected_reason,
    )


def test_gateway_parser_accepts_token_text_and_reasoning():
    line = json.dumps({
        "choices": [{
            "message": {
                "token_text": "answer-token",
                "reasoning_token_text": "thinking-token",
            },
            "finish_reason": None,
        }]
    })
    chunk = _parse_gateway_stream_line(line)
    assert chunk is not None
    assert chunk.content == "answer-token"
    assert chunk.reasoning_content == "thinking-token"


def test_gateway_parser_accepts_data_without_space():
    payload = json.dumps({
        "choices": [{"delta": {}, "finish_reason": "length"}]
    })
    chunk = _parse_gateway_stream_line(f"data:{payload}")
    assert chunk is not None
    assert chunk.finish_reason == "length"


def test_gateway_parser_preserves_streamed_tool_calls():
    payload = json.dumps({
        "choices": [{
            "delta": {
                "tool_calls": [{
                    "index": 0,
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": '{"file_path":"test.py"}',
                    },
                }],
            },
            "finish_reason": "tool_calls",
        }]
    })

    chunk = _parse_gateway_stream_line(f"data: {payload}")

    assert chunk is not None
    assert chunk.finish_reason == "tool_calls"
    assert chunk.tool_calls is not None
    assert chunk.tool_calls[0].id == "call-1"
    assert chunk.tool_calls[0].name == "write_file"
    assert chunk.tool_calls[0].arguments == '{"file_path":"test.py"}'


def test_gateway_parser_leaves_missing_tool_call_index_unset():
    payload = json.dumps({
        "choices": [{
            "delta": {
                "tool_calls": [{
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": ""},
                }],
            },
            "finish_reason": None,
        }]
    })

    chunk = _parse_gateway_stream_line(f"data: {payload}")

    assert chunk is not None
    assert chunk.tool_calls is not None
    assert chunk.tool_calls[0].index is None


def test_gateway_streamed_tool_calls_without_index_keep_arguments_separate():
    frames = [
        {"id": "call-1", "type": "function", "function": {"name": "read_file", "arguments": ""}},
        {"id": "", "function": {"arguments": '{"file_path":"a.txt"}'}},
        {"id": "call-2", "type": "function", "function": {"name": "write_file", "arguments": ""}},
        {"id": "", "function": {"arguments": '{"file_path":"b.txt"}'}},
    ]

    merged = None
    for frame in frames:
        chunk = _parse_gateway_stream_line(json.dumps({
            "choices": [{"delta": {"tool_calls": [frame]}, "finish_reason": None}],
        }))
        assert chunk is not None
        merged = chunk if merged is None else merged + chunk

    assert [tc.id for tc in merged.tool_calls] == ["call-1", "call-2"]
    assert [tc.arguments for tc in merged.tool_calls] == [
        '{"file_path":"a.txt"}',
        '{"file_path":"b.txt"}',
    ]


def test_gateway_parser_surfaces_nested_upstream_error():
    line = "data: " + json.dumps({
        "message": json.dumps({
            "error": {"message": "This model's maximum context length is 16384 tokens."}
        })
    })
    with pytest.raises(ValueError, match="maximum context length is 16384"):
        _parse_gateway_stream_line(line)


def test_gateway_parser_accepts_plain_json_chat_completion():
    line = json.dumps({
        "choices": [{
            "message": {"role": "assistant", "content": "plain-json-answer"},
            "finish_reason": "stop",
        }]
    })
    chunk = _parse_gateway_stream_line(line)
    assert chunk is not None
    assert chunk.content == "plain-json-answer"
    assert chunk.finish_reason == "stop"


def test_parse_stream_chunk_keeps_usage_only_chunk():
    client = OpenAIModelClient(
        ModelRequestConfig(model="qwen"),
        ModelClientConfig(
            client_provider="OpenAI",
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
        ),
    )
    chunk = _Obj(
        usage=_Obj(prompt_tokens=1, completion_tokens=0, total_tokens=1),
        prompt_token_ids=None,
        choices=[],
    )
    parsed = client._parse_stream_chunk(chunk)
    assert parsed is not None
    assert parsed.content == ""
    assert parsed.usage_metadata is not None
    assert parsed.usage_metadata.total_tokens == 1


def test_parse_stream_chunk_reads_token_text():
    client = _affinity_client()
    chunk = _Obj(
        usage=None,
        prompt_token_ids=None,
        choices=[
            _Obj(
                delta=_Obj(content=""),
                message=_Obj(token_text="tok", reasoning_token_text="think"),
                finish_reason=None,
                token_ids=None,
                logprobs=None,
            )
        ],
    )
    parsed = client._parse_stream_chunk(chunk)
    assert parsed is not None
    assert parsed.content == "tok"
    assert parsed.reasoning_content == "think"


def _mock_http_client(response, requests=None):
    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            if requests is not None:
                requests.append(_kwargs)
            return response

    return lambda **_kwargs: _Client()


class _FakeResponse:
    def __init__(self, *, status_code=200, headers=None, body=b"", lines=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._body = body
        self._lines = lines

    async def aread(self):
        return self._body

    async def aiter_lines(self):
        for line in self._lines or []:
            yield line

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None


@pytest.mark.asyncio
async def test_affinity_stream_parses_sse_when_content_type_wrong(monkeypatch):
    client = _affinity_client()
    payload = json.dumps({
        "choices": [{"delta": {"content": "hello"}, "finish_reason": None}]
    })
    body = f"data: {payload}\n\ndata: [DONE]\n".encode("utf-8")
    monkeypatch.setattr(
        "openjiuwen.core.foundation.llm.model_clients.openai_model_client.httpx.AsyncClient",
        _mock_http_client(_FakeResponse(
            headers={"Content-Type": "application/octet-stream"},
            body=body,
        )),
    )
    chunks = [
        chunk
        async for chunk in client._iter_affinity_gateway_stream({"model": "qwen"})
    ]
    assert [chunk.content for chunk in chunks] == ["hello"]


@pytest.mark.asyncio
async def test_affinity_stream_rejects_usage_only_response(monkeypatch):
    client = _affinity_client()
    body = json.dumps({
        "choices": [],
        "usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1},
    })

    monkeypatch.setattr(
        "openjiuwen.core.foundation.llm.model_clients.openai_model_client.httpx.AsyncClient",
        _mock_http_client(_FakeResponse(
            headers={"Content-Type": "application/json"},
            body=body.encode("utf-8"),
        )),
    )
    with pytest.raises(ValueError, match="raw_samples="):
        _ = [
            chunk
            async for chunk in client._iter_affinity_gateway_stream({"model": "qwen"})
        ]


@pytest.mark.parametrize("with_content", [False, True])
def test_gateway_parser_preserves_usage(with_content):
    choices = [{"delta": {"content": "answer"}, "finish_reason": "stop"}] if with_content else []
    chunk = _parse_gateway_stream_line(json.dumps({
        "model": "served-model",
        "choices": choices,
        "usage": {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105},
    }))

    assert chunk is not None
    assert chunk.content == ("answer" if with_content else "")
    assert chunk.finish_reason == ("stop" if with_content else "null")
    assert chunk.usage_metadata.model_name == "served-model"
    assert chunk.usage_metadata.input_tokens == 100
    assert chunk.usage_metadata.output_tokens == 5
    assert chunk.usage_metadata.total_tokens == 105


@pytest.mark.parametrize("usage", [None, {}])
def test_gateway_parser_does_not_invent_missing_usage(usage):
    assert _parse_gateway_stream_line(json.dumps({"choices": [], "usage": usage})) is None
    chunk = _parse_gateway_stream_line(json.dumps({
        "choices": [{"delta": {"content": "answer"}}], "usage": usage,
    }))
    assert chunk.content == "answer"
    assert chunk.usage_metadata is None


def test_gateway_parser_preserves_explicit_zero_usage_and_model_fallback():
    chunk = _parse_gateway_stream_line(json.dumps({
        "choices": [],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }), model_name="requested-model")
    assert chunk.usage_metadata is not None
    assert chunk.usage_metadata.model_name == "requested-model"
    assert chunk.usage_metadata.total_tokens == 0
    assert chunk.usage_metadata.cache_read_tokens is None
    assert chunk.usage_metadata.cache_creation_input_tokens is None


@pytest.mark.parametrize("cost", [
    {"cost": 0.3},
    {"cost": {"input_cost": 0.1, "output_cost": 0.2, "total_cost": 0.3}},
    {"usage_cost": {"prompt_cost": 0.1, "completion_cost": 0.2, "total_cost": 0.3}},
    {"cost_details": {"upstream_inference_prompt_cost": 0.1,
                      "upstream_inference_completions_cost": 0.2,
                      "upstream_inference_cost": 0.3}},
])
def test_gateway_and_sdk_usage_mapping_agree(cost):
    usage = {
        "prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105,
        "prompt_tokens_details": {"cached_tokens": 0},
        "prompt_cache_miss_tokens": 100,
        "cache_creation_input_tokens": 7,
        "completion_tokens_details": {"reasoning_tokens": 2},
        **cost,
    }
    gateway = _parse_gateway_stream_line(json.dumps({
        "model": "served-model", "choices": [], "usage": usage,
    }))
    sdk_usage = _Obj(**{
        key: _Obj(**value) if isinstance(value, dict) else value
        for key, value in usage.items()
    })
    sdk = _affinity_client()._parse_stream_chunk(_Obj(
        model="served-model", choices=[], usage=sdk_usage,
    ))

    assert gateway.usage_metadata == sdk.usage_metadata
    assert gateway.usage_metadata.cache_read_tokens == 0
    assert gateway.usage_metadata.cache_miss_tokens == 100
    assert gateway.usage_metadata.cache_write_tokens == 7
    assert gateway.usage_metadata.cache_creation_input_tokens == 7
    assert gateway.usage_metadata.cache_authoritative is True
    assert gateway.usage_metadata.reasoning_tokens == 2
    assert gateway.usage_metadata.total_cost == pytest.approx(0.3)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["sse", "wrong-content-type", "json"])
@pytest.mark.parametrize("tool_call", [False, True])
async def test_affinity_public_stream_keeps_final_usage(monkeypatch, transport, tool_call):
    client = _affinity_client()
    delta = {"tool_calls": [{"id": "call-1", "index": 0, "type": "function",
                             "function": {"name": "read_file", "arguments": '{"path":"a"}'}}]} if tool_call else {
        "content": "answer", "reasoning_content": "thinking",
    }
    finish_reason = "tool_calls" if tool_call else "stop"
    usage = {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105,
             "prompt_tokens_details": {"cached_tokens": 40}}
    # An earlier cumulative usage must not be added to the final usage.
    payloads = [
        {"choices": [{"delta": delta, "finish_reason": None}],
         "usage": {"prompt_tokens": 100, "completion_tokens": 1, "total_tokens": 101}},
        {"choices": [{"delta": {}, "finish_reason": finish_reason}]},
        {"choices": [], "usage": usage},
    ]
    lines = [f"data: {json.dumps(payload)}" for payload in payloads] + ["data: [DONE]"]
    if transport == "json":
        payload = {"choices": [{"message": delta, "finish_reason": finish_reason}], "usage": usage}
        response = _FakeResponse(headers={"Content-Type": "application/json"},
                                 body=json.dumps(payload).encode())
    else:
        response = _FakeResponse(
            headers={"Content-Type": "text/event-stream" if transport == "sse" else "application/octet-stream"},
            lines=lines, body="\n\n".join(lines).encode(),
        )
    requests = []
    events = AsyncMock()
    monkeypatch.setattr(
        "openjiuwen.core.foundation.llm.model_clients.openai_model_client.httpx.AsyncClient",
        _mock_http_client(response, requests),
    )
    monkeypatch.setattr("openjiuwen.core.foundation.llm.model_clients.openai_model_client.trigger", events)
    monkeypatch.setattr(client, "_create_async_openai_client", MagicMock())

    chunks = [chunk async for chunk in client.stream(messages="hello", model="requested-model")]
    final = chunks[0]
    for chunk in chunks[1:]:
        final = final + chunk

    assert requests[0]["json"]["stream_options"]["include_usage"] is True
    assert final.finish_reason == finish_reason
    assert final.content == ("" if tool_call else "answer")
    assert (final.reasoning_content or "") == ("" if tool_call else "thinking")
    if tool_call:
        assert len(final.tool_calls) == 1
        assert final.tool_calls[0].arguments == '{"path":"a"}'
    assert final.usage_metadata.model_name == "requested-model"
    assert final.usage_metadata.input_tokens == 100
    assert final.usage_metadata.output_tokens == 5
    assert final.usage_metadata.total_tokens == 105
    assert final.usage_metadata.cache_tokens == 40
    outputs = [call for call in events.await_args_list if "usage" in call.kwargs]
    assert len(outputs) == 1
    assert outputs[0].kwargs["usage"] == final.usage_metadata


@pytest.mark.asyncio
async def test_affinity_stream_summarizes_html_error_page(monkeypatch):
    client = _affinity_client()
    html = (
        "<!DOCTYPE html><html><head><title>Not Found | opencode</title></head>"
        "<body><h1>404 - Page Not Found</h1></body></html>"
    )
    monkeypatch.setattr(
        "openjiuwen.core.foundation.llm.model_clients.openai_model_client.httpx.AsyncClient",
        _mock_http_client(_FakeResponse(status_code=404, body=html.encode("utf-8"))),
    )

    with pytest.raises(ValueError) as caught:
        _ = [
            chunk
            async for chunk in client._iter_affinity_gateway_stream({"model": "qwen"})
        ]

    message = str(caught.value)
    assert message.startswith("API returned error 404:")
    assert "HTTP 404" in message
    assert "Not Found | opencode" in message
    assert "<!DOCTYPE" not in message


@pytest.mark.asyncio
async def test_affinity_stream_keeps_plain_http_error_body(monkeypatch):
    client = _affinity_client()
    monkeypatch.setattr(
        "openjiuwen.core.foundation.llm.model_clients.openai_model_client.httpx.AsyncClient",
        _mock_http_client(_FakeResponse(status_code=400, body=b"model not found")),
    )

    with pytest.raises(ValueError, match=r"API returned error 400: model not found"):
        _ = [
            chunk
            async for chunk in client._iter_affinity_gateway_stream({"model": "qwen"})
        ]


_RESPONSES_OK_STREAM = (
    "event: response.output_text.delta\n"
    'data: {"delta":"ok"}\n\n'
    "event: response.completed\n"
    'data: {"response":{"id":"resp-1","status":"completed"}}\n\n'
)


# The affinity gateway speaks Chat Completions only. In Responses mode, however the client is
# built, affinity is reported as unsupported with one warning, and no affinity fields are sent.
@pytest.mark.asyncio
@pytest.mark.parametrize("build", ["factory", "direct"])
async def test_responses_mode_turns_affinity_off_with_one_warning(monkeypatch, build):
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=_RESPONSES_OK_STREAM, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(
        ResponsesModelClient,
        "_make_responses_transport",
        lambda self, *, timeout: OpenAIAccountResponsesTransport(transport=httpx.MockTransport(handler)),
    )
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        api_key="mock-api-key",
        api_base="https://example.test/v1",
        api_mode="responses",
        extensions={"kv_cache": {"mode": "affinity"}},
        verify_ssl=False,
    )
    if build == "factory":
        model = Model(client_config, ModelRequestConfig(model="qwen"))
    else:
        model = object.__new__(Model)
        model._client = OpenAIModelClient(ModelRequestConfig(model="qwen"), client_config)
    sdk_client = AsyncMock()

    with patch.object(OpenAIModelClient, "_create_async_openai_client", return_value=sdk_client), patch(
        "openjiuwen.core.foundation.llm.model_clients.responses_model_client.llm_logger"
    ) as logger:
        hint = model.build_kv_cache_affinity_invoke_kwargs(
            session_id="sess",
            parent_session_id="parent",
            turn_num=2,
            enable_kv_cache_affinity=True,
        )
        await model.invoke("hello", **hint)
        evicted = await model.evict_kvc(session_id="sess", parent_session_id="parent")
        supported = [model.supports_kv_cache_affinity(), model.supports_kv_cache_affinity()]

    assert hint == {}
    assert evicted is False
    assert supported == [False, False]
    assert len(requests) == 1
    assert {"parent_session_id", "turn_num", "agent_hint"}.isdisjoint(json.loads(requests[0].content))
    sdk_client.chat.completions.create.assert_not_called()
    logger.warning.assert_called_once()
    assert "Chat Completions only" in logger.warning.call_args.args[0]
