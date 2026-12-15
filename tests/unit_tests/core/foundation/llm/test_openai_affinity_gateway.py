# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import (
    OpenAIModelClient,
    _chat_completions_url,
    _format_exception_detail,
    _parse_gateway_stream_line,
    _should_omit_authorization,
)
from openjiuwen.core.foundation.llm.schema.config import LLMAuthMode, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.utils.openai_urls import normalize_openai_base_url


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
    sdk_client.chat.completions.create = AsyncMock(return_value=_Obj())

    with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
        result = await getattr(model, action)(
            session_id="child",
            parent_session_id="parent",
            turn_num=5,
            messages=None,
            tools=None,
        )

    assert result is True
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


@pytest.mark.asyncio
async def test_affinity_gateway_stream_refusal_closes_http_and_falls_back_with_compaction_timeout(monkeypatch):
    import json
    from types import SimpleNamespace
    from openjiuwen.core.context_engine.context.compression_scope import context_compression_operation
    from openjiuwen.core.context_engine.processor.forked.compressor.support.compression_executor import (
        CompressionError,
        CompressionExecutor,
        CompressionRequest,
    )
    from openjiuwen.core.foundation.llm.model import Model
    from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig, ProviderType

    lifecycle: list[str] = []

    class _TrackedHttpResponse:
        def __init__(
            self,
            *,
            status_code: int,
            body: bytes,
            headers: dict | None = None,
            fail_after_first: bool = False,
        ):
            self.status_code = status_code
            self._body = body
            self.headers = headers or {"Content-Type": "application/json"}
            self._fail_after_first = fail_after_first

        async def __aenter__(self):
            lifecycle.append("response_enter")
            return self

        async def __aexit__(self, exc_type, exc, tb):
            lifecycle.append("response_exit")

        async def aread(self) -> bytes:
            return self._body

        async def aiter_lines(self):
            if self._fail_after_first:
                payload = json.dumps({"choices": [{"delta": {"content": "first"}, "finish_reason": None}]})
                yield f"data: {payload}"
                raise RuntimeError("mid-stream reset")
            for line in self._body.decode("utf-8", errors="replace").splitlines():
                yield line

    def _make_tracked_client(responses: list[_TrackedHttpResponse], recorded_bodies: list[dict]):
        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                lifecycle.append("client_enter")
                return self

            async def __aexit__(self, exc_type, exc, tb):
                lifecycle.append("client_exit")

            def stream(self, method, url, headers=None, json=None):
                recorded_bodies.append(dict(json or {}))
                return responses.pop(0)

        return _Client

    def _build_affinity_model():
        cfg = ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.example.com/v1",
            verify_ssl=False,
            timeout=1800.0,
            compaction_timeout=123.0,
            custom_headers={"x-custom": "1"},
        )
        m = Model(model_client_config=cfg, model_config=ModelRequestConfig(model="qwen-affinity"))
        m._client._kv_cache_mode = lambda: "affinity"
        return m

    # 1. HTTP 400 rejecting `stream` -> closes HTTP before invoke fallback, passes compaction_timeout
    lifecycle.clear()
    recorded_bodies: list[dict] = []
    stream_refusal_body = json.dumps({
        "error": {
            "message": "Unsupported parameter: stream",
            "type": "invalid_request_error",
            "param": "stream",
            "code": "unsupported_parameter",
        }
    }).encode("utf-8")
    monkeypatch.setattr(
        "openjiuwen.core.foundation.llm.model_clients.openai_model_client.httpx.AsyncClient",
        _make_tracked_client([_TrackedHttpResponse(status_code=400, body=stream_refusal_body)], recorded_bodies),
    )
    model = _build_affinity_model()
    sdk_invoke_calls: list[dict] = []

    async def fake_sdk_create(**kwargs):
        lifecycle.append("fallback_sdk_create")
        sdk_invoke_calls.append(kwargs)
        return SimpleNamespace(
            id="resp-fallback-1",
            model="qwen-affinity",
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="bounded invoke fallback", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

    fake_sdk_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_sdk_create))
    )
    monkeypatch.setattr(model._client, "_create_async_openai_client", lambda **_: fake_sdk_client)
    with context_compression_operation("op-affinity-stream-refusal"):
        res = await CompressionExecutor(model, enable_streaming=True).invoke(
            CompressionRequest(prompt="summarize")
        )
    assert res.response.content == "bounded invoke fallback"
    assert len(sdk_invoke_calls) == 1
    assert sdk_invoke_calls[0]["timeout"] == 123.0
    assert lifecycle.index("response_exit") < lifecycle.index("fallback_sdk_create")
    assert lifecycle.index("client_exit") < lifecycle.index("fallback_sdk_create")

    # 2. HTTP 400 rejecting `stream_options` -> closes HTTP, retries streaming without stream_options, caches model
    lifecycle.clear()
    recorded_bodies.clear()
    stream_opts_body = json.dumps({
        "error": {
            "message": "Unknown parameter: stream_options",
            "type": "invalid_request_error",
            "param": "stream_options",
            "code": "unknown_parameter",
        }
    }).encode("utf-8")
    sse_chunk = json.dumps({"choices": [{"delta": {"content": "streamed-ok"}, "finish_reason": "stop"}]})
    sse_ok = f"data: {sse_chunk}\n\ndata: [DONE]\n".encode("utf-8")
    monkeypatch.setattr(
        "openjiuwen.core.foundation.llm.model_clients.openai_model_client.httpx.AsyncClient",
        _make_tracked_client(
            [
                _TrackedHttpResponse(status_code=400, body=stream_opts_body),
                _TrackedHttpResponse(status_code=200, body=sse_ok, headers={"Content-Type": "text/event-stream"}),
            ],
            recorded_bodies,
        ),
    )
    model2 = _build_affinity_model()
    invoke_calls2: list[dict] = []

    async def forbid_invoke(**kwargs):
        invoke_calls2.append(kwargs)
        raise AssertionError("invoke fallback must not run for stream_options rejection")

    model2._client.invoke = forbid_invoke
    with context_compression_operation("op-affinity-stream-options"):
        res2 = await CompressionExecutor(model2, enable_streaming=True).invoke(
            CompressionRequest(prompt="summarize")
        )
    assert res2.response.content == "streamed-ok"
    assert invoke_calls2 == []
    assert len(recorded_bodies) == 2
    assert "stream_options" in recorded_bodies[0]
    assert "stream_options" not in recorded_bodies[1]
    assert lifecycle[:4] == ["client_enter", "response_enter", "response_exit", "client_exit"]
    assert "qwen-affinity" in model2._client._chat_request_fallback._models_rejecting_stream_options

    # 3. Narrow-fallback guards: unrelated 400 and mid-stream error both close HTTP and never fall back
    lifecycle.clear()
    unrelated_400 = json.dumps({
        "error": {"message": "Invalid messages", "type": "invalid_request_error", "param": "messages"}
    }).encode("utf-8")
    monkeypatch.setattr(
        "openjiuwen.core.foundation.llm.model_clients.openai_model_client.httpx.AsyncClient",
        _make_tracked_client(
            [
                _TrackedHttpResponse(status_code=400, body=unrelated_400),
                _TrackedHttpResponse(
                    status_code=200,
                    body=b"",
                    headers={"Content-Type": "text/event-stream"},
                    fail_after_first=True,
                ),
            ],
            recorded_bodies,
        ),
    )
    model3 = _build_affinity_model()
    model3._client.invoke = forbid_invoke
    with context_compression_operation("op-affinity-narrow-guards"):
        with pytest.raises(CompressionError):
            await CompressionExecutor(model3, enable_streaming=True).invoke(CompressionRequest(prompt="summarize"))
        with pytest.raises(CompressionError):
            await CompressionExecutor(model3, enable_streaming=True).invoke(CompressionRequest(prompt="summarize"))
    assert lifecycle.count("response_exit") == 2
    assert lifecycle.count("client_exit") == 2
