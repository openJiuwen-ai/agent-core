# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import (
    ModelClientConfig,
    ModelRequestConfig,
    UserMessage,
)
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import (
    ModelParamRule,
    OpenAIModelClient,
    _AffinityGatewayHTTPError,
    _finish_reason_normalize_enabled,
    _normalize_missing_finish_reason,
    _parse_gateway_stream_line,
)
from openjiuwen.core.foundation.llm.schema.config import LLMAuthMode
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk


def _make_client() -> OpenAIModelClient:
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        api_key="sk-test-key",
        api_base="https://api.openai.com/v1",
        timeout=60.0,
        verify_ssl=False,
    )
    # temperature 默认已改为 None（不下发采样参数）；采样兼容性用例需要显式给出，
    # 否则请求里没有 temperature，重试逻辑不会被触发。
    request_config = ModelRequestConfig(model="MiniMax-M3", temperature=0.95)
    return OpenAIModelClient(request_config, client_config)


class _Obj:
    """Small object with explicit attrs; avoids MagicMock's auto-created fields."""

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _OpenAIStyleError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None, body: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def _response(content: str = "ok") -> _Obj:
    return _Obj(
        choices=[
            _Obj(
                message=_Obj(content=content),
                finish_reason="stop",
            )
        ],
        usage=None,
    )


def _stream_chunk(content: str, *, finish_reason: str | None = None) -> _Obj:
    return _Obj(
        choices=[
            _Obj(
                delta=_Obj(content=content),
                finish_reason=finish_reason,
            )
        ],
        usage=None,
    )


async def _stream_response(*contents: str):
    for content in contents:
        yield _stream_chunk(content)


def _mock_sdk_client(*side_effects) -> AsyncMock:
    client = AsyncMock()
    client.chat.completions.create = AsyncMock(side_effect=list(side_effects))
    return client


def _unsupported_disabled_thinking_error() -> _OpenAIStyleError:
    return _OpenAIStyleError(
        "Error code: 400 - {'error': {'code': '1210', "
        "'message': '该模型始终思考，不支持关闭思考；请使用 low、high 或 max。'}}",
        status_code=400,
        body={
            "error": {
                "code": "1210",
                "message": "该模型始终思考，不支持关闭思考；请使用 low、high 或 max。",
            }
        },
    )


class TestApplyModelSpecificParams:

    def test_minimax_m_injects_reasoning_split(self):
        client = _make_client()
        params: dict = {}
        client._apply_model_specific_params("MiniMax-M3", params)

        assert params["extra_body"] == {"reasoning_split": True}

    def test_non_minimax_model_leaves_params_untouched(self):
        client = _make_client()
        params: dict = {}
        client._apply_model_specific_params("gpt-4o", params)

        assert "extra_body" not in params

    def test_existing_extra_body_preserved_and_merged(self):
        client = _make_client()
        params: dict = {"extra_body": {"return_token_ids": True}}
        client._apply_model_specific_params("MiniMax-M3", params)

        assert params["extra_body"] == {
            "return_token_ids": True,
            "reasoning_split": True,
        }

    def test_none_model_is_noop(self):
        client = _make_client()
        params: dict = {"extra_body": {"existing": 1}}
        client._apply_model_specific_params(None, params)

        assert params == {"extra_body": {"existing": 1}}

    def test_subclass_extending_rules_keeps_parent_rules_intact(self):
        class _Sub(OpenAIModelClient):
            _MODEL_PARAM_RULES = OpenAIModelClient._MODEL_PARAM_RULES + (
                ModelParamRule(
                    name="deepseek_force_thinking",
                    predicate=lambda m: m == "deepseek-reasoner",
                    extra_body_fields={"enable_thinking": True},
                ),
            )

        client = _Sub(ModelRequestConfig(model="deepseek-reasoner"),
                      ModelClientConfig(client_provider="OpenAI",
                                        api_key="sk-test-key",
                                        api_base="https://api.openai.com/v1",
                                        timeout=60.0,
                                        verify_ssl=False))

        params: dict = {}
        client._apply_model_specific_params("deepseek-reasoner", params)

        assert params["extra_body"] == {"enable_thinking": True}

        assert _Sub._MODEL_PARAM_RULES is not OpenAIModelClient._MODEL_PARAM_RULES
        assert OpenAIModelClient._MODEL_PARAM_RULES[0].name == "minimax_reasoning_split"

    def test_subclass_rule_does_not_leak_into_parent(self):
        original_count = len(OpenAIModelClient._MODEL_PARAM_RULES)

        class _Another(OpenAIModelClient):
            _MODEL_PARAM_RULES = OpenAIModelClient._MODEL_PARAM_RULES + (
                ModelParamRule(
                    name="extra_rule",
                    predicate=lambda m: m.startswith("X-"),
                    extra_body_fields={"x": 1},
                ),
            )

        params: dict = {}
        OpenAIModelClient(ModelRequestConfig(model="X-1"),
                          ModelClientConfig(client_provider="OpenAI",
                                            api_key="sk-test-key",
                                            api_base="https://api.openai.com/v1",
                                            timeout=60.0,
                                            verify_ssl=False))._apply_model_specific_params("X-1", params)

        assert "extra_body" not in params, "subclass rule must not leak into parent"
        assert len(OpenAIModelClient._MODEL_PARAM_RULES) == original_count
        assert len(_Another._MODEL_PARAM_RULES) == original_count + 1

    def test_predicate_match(self):
        class _WithPredicate(OpenAIModelClient):
            _MODEL_PARAM_RULES = (
                ModelParamRule(
                    name="custom_predicate",
                    predicate=lambda m: m in {"special-a", "special-b"},
                    extra_body_fields={"flag": True},
                ),
            )

        client = _WithPredicate(ModelRequestConfig(model="special-a"),
                                 ModelClientConfig(client_provider="OpenAI",
                                                   api_key="sk-test-key",
                                                   api_base="https://api.openai.com/v1",
                                                   timeout=60.0,
                                                   verify_ssl=False))

        params_a: dict = {}
        client._apply_model_specific_params("special-a", params_a)
        assert params_a["extra_body"] == {"flag": True}

        params_c: dict = {}
        client._apply_model_specific_params("special-c", params_c)
        assert "extra_body" not in params_c

    def test_multiple_matching_rules_merge_extra_body(self):
        class _Multi(OpenAIModelClient):
            _MODEL_PARAM_RULES = OpenAIModelClient._MODEL_PARAM_RULES + (
                ModelParamRule(
                    name="rule_a",
                    predicate=lambda m: m == "combo-model",
                    extra_body_fields={"field_a": 1},
                ),
                ModelParamRule(
                    name="rule_b",
                    predicate=lambda m: m == "combo-model",
                    extra_body_fields={"field_b": 2},
                ),
            )

        client = _Multi(ModelRequestConfig(model="combo-model"),
                       ModelClientConfig(client_provider="OpenAI",
                                         api_key="sk-test-key",
                                         api_base="https://api.openai.com/v1",
                                         timeout=60.0,
                                         verify_ssl=False))

        params: dict = {"extra_body": {"return_token_ids": True}}
        client._apply_model_specific_params("combo-model", params)

        assert params["extra_body"] == {
            "return_token_ids": True,
            "field_a": 1,
            "field_b": 2,
        }

    def test_later_rule_overrides_earlier_same_field(self):
        class _Override(OpenAIModelClient):
            _MODEL_PARAM_RULES = (
                ModelParamRule(
                    name="first",
                    predicate=lambda m: m == "dup-model",
                    extra_body_fields={"shared": "from-first", "only_first": True},
                ),
                ModelParamRule(
                    name="second",
                    predicate=lambda m: m == "dup-model",
                    extra_body_fields={"shared": "from-second", "only_second": True},
                ),
            )

        client = _Override(ModelRequestConfig(model="dup-model"),
                           ModelClientConfig(client_provider="OpenAI",
                                             api_key="sk-test-key",
                                             api_base="https://api.openai.com/v1",
                                             timeout=60.0,
                                             verify_ssl=False))

        params: dict = {}
        client._apply_model_specific_params("dup-model", params)

        assert params["extra_body"] == {
            "shared": "from-second",
            "only_first": True,
            "only_second": True,
        }

    def test_empty_extra_body_fields_skipped(self):
        class _Empty(OpenAIModelClient):
            _MODEL_PARAM_RULES = (
                ModelParamRule(
                    name="empty_rule",
                    predicate=lambda m: m == "empty-model",
                    extra_body_fields={},
                ),
            )

        client = _Empty(ModelRequestConfig(model="empty-model"),
                        ModelClientConfig(client_provider="OpenAI",
                                          api_key="sk-test-key",
                                          api_base="https://api.openai.com/v1",
                                          timeout=60.0,
                                          verify_ssl=False))

        params: dict = {}
        client._apply_model_specific_params("empty-model", params)

        assert "extra_body" not in params

    def test_subclass_replacing_rules_drops_parent_rules(self):
        class _Replace(OpenAIModelClient):
            _MODEL_PARAM_RULES = (
                ModelParamRule(
                    name="only_rule",
                    predicate=lambda m: m == "solo-model",
                    extra_body_fields={"solo": True},
                ),
            )

        client = _Replace(ModelRequestConfig(model="MiniMax-M3"),
                          ModelClientConfig(client_provider="OpenAI",
                                            api_key="sk-test-key",
                                            api_base="https://api.openai.com/v1",
                                            timeout=60.0,
                                            verify_ssl=False))

        params: dict = {}
        client._apply_model_specific_params("MiniMax-M3", params)

        assert "extra_body" not in params, "parent minimax rule must not apply when subclass replaces the tuple"

        params_solo: dict = {}
        client._apply_model_specific_params("solo-model", params_solo)
        assert params_solo["extra_body"] == {"solo": True}

    def test_default_minimax_predicate_is_case_sensitive(self):
        client = _make_client()
        params: dict = {}
        client._apply_model_specific_params("minimax-m3", params)

        assert "extra_body" not in params


class TestUtf8SafeRequestParams:
    """Gate: lone UTF-16 surrogates must not reach OpenAI JSON encode."""

    @staticmethod
    def _assert_utf8_json_encodable(params: dict) -> None:
        json.dumps(params, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")

    def test_build_request_params_strips_lone_surrogate(self):
        client = _make_client()
        # U+D83D is a high surrogate half; pairing with U+DE00 would form 😀, alone it is illegal UTF-8.
        lone_high = "前置\ud83d后置"
        lone_low = "尾\udc00半"
        intact_emoji = "完整\U0001F600表情"
        params = client._build_request_params(
            messages=[{"role": "user", "content": f"{lone_high}|{lone_low}|{intact_emoji}"}],
            tools=None,
            temperature=None,
            top_p=None,
            model=None,
            stop=None,
            max_tokens=None,
            stream=True,
        )
        self._assert_utf8_json_encodable(params)
        content = params["messages"][0]["content"]
        assert "\ud83d" not in content
        assert "\udc00" not in content
        assert "\U0001F600" in content
        assert "前置" in content and "后置" in content

    def test_build_request_params_sanitizes_nested_tool_strings(self):
        client = _make_client()
        params = client._build_request_params(
            messages=[{"role": "user", "content": "ok"}],
            tools=[{
                "type": "function",
                "function": {
                    "name": "demo",
                    "description": "desc\ud83d",
                    "parameters": {
                        "type": "object",
                        "properties": {"q": {"type": "string", "description": "q\udc00"}},
                    },
                },
            }],
            temperature=None,
            top_p=None,
            model=None,
            stop=None,
            max_tokens=None,
            stream=False,
        )
        self._assert_utf8_json_encodable(params)
        dumped = json.dumps(params, ensure_ascii=False)
        assert "\ud83d" not in dumped
        assert "\udc00" not in dumped


class TestUtf8SafeInboundAssistantReply:
    """Gate: inbound LLM stream/non-stream text must be UTF-8 safe before WS/history."""

    def test_assistant_message_chunk_replaces_lone_surrogate(self):
        from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk

        chunk = AssistantMessageChunk(
            content="【注入】\ud83d【结束】\U0001F600",
            reasoning_content="想\ud83d法",
        )
        assert "\ud83d" not in chunk.content
        assert "\ufffd" in chunk.content
        assert "\U0001F600" in chunk.content
        assert "【注入】" in chunk.content and "【结束】" in chunk.content
        assert "\ud83d" not in (chunk.reasoning_content or "")
        assert "\ufffd" in (chunk.reasoning_content or "")
        # Must survive JSON UTF-8 encode used on wire/history paths.
        json.dumps(
            {"content": chunk.content, "reasoning": chunk.reasoning_content},
            ensure_ascii=False,
        ).encode("utf-8")

    def test_tool_call_arguments_sanitized_on_construct(self):
        from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall

        tc = ToolCall(
            id="call_1",
            type="function",
            name="demo",
            arguments='{"q":"坏\ud83d"}',
            index=0,
        )
        assert "\ud83d" not in tc.arguments
        assert "\ufffd" in tc.arguments
        tc.arguments.encode("utf-8")

    def test_parse_stream_chunk_sanitizes_delta_content(self):
        client = _make_client()

        class _Fn:
            name = ""
            arguments = '{"x":"\ud83d"}'

        class _Tc:
            id = "c1"
            index = 0
            function = _Fn()

        class _Choice:
            finish_reason = None
            delta = _Delta(
                content="答\ud83d案\U0001F600",
                reasoning_content="理\ud83d由",
                tool_calls=[_Tc()],
            )
            logprobs = None
            token_ids = None

        class _Chunk:
            choices = [_Choice()]
            usage = None
            id = "chatcmpl-test"
            model = "GLM-5.3-Flash"
            prompt_token_ids = None
            system_fingerprint = None
            service_tier = None

        parsed = client._parse_stream_chunk(_Chunk())
        assert parsed is not None
        assert "\ud83d" not in parsed.content
        assert "\ufffd" in parsed.content
        assert "\U0001F600" in parsed.content
        assert "\ud83d" not in (parsed.reasoning_content or "")
        assert parsed.tool_calls
        assert "\ud83d" not in parsed.tool_calls[0].arguments
        json.dumps(
            {
                "content": parsed.content,
                "reasoning": parsed.reasoning_content,
                "args": parsed.tool_calls[0].arguments,
            },
            ensure_ascii=False,
        ).encode("utf-8")


class TestParseGatewayStreamLine:
    """affinity 网关行解析必须透传 tool_calls（流式 delta / 非流式 message 两种形态）。"""

    def test_parses_streaming_delta_tool_calls(self):
        line = "data: " + json.dumps({
            "choices": [{
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "apply_ops", "arguments": '{"ops": []}'},
                        }
                    ]
                },
                "finish_reason": None,
            }],
        })
        chunk = _parse_gateway_stream_line(line)
        assert chunk is not None
        assert chunk.tool_calls is not None
        assert len(chunk.tool_calls) == 1
        tc = chunk.tool_calls[0]
        assert tc.id == "call_1"
        assert tc.type == "function"
        assert tc.name == "apply_ops"
        assert tc.arguments == '{"ops": []}'
        assert tc.index == 0

    def test_parses_non_streaming_message_tool_calls(self):
        payload = json.dumps({
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {"name": "read_slide", "arguments": '{"slide": 1}'},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }],
        })
        chunk = _parse_gateway_stream_line(payload)
        assert chunk is not None
        assert chunk.tool_calls is not None
        assert len(chunk.tool_calls) == 1
        assert chunk.tool_calls[0].name == "read_slide"
        assert chunk.tool_calls[0].arguments == '{"slide": 1}'

    def test_without_tool_calls_keeps_content_and_reasoning(self):
        line = "data: " + json.dumps({
            "choices": [{
                "delta": {"content": "hi", "reasoning_content": "think"},
                "finish_reason": None,
            }],
        })
        chunk = _parse_gateway_stream_line(line)
        assert chunk is not None
        assert chunk.content == "hi"
        assert chunk.reasoning_content == "think"
        assert chunk.tool_calls is None

    def test_tolerates_missing_function_block(self):
        line = "data: " + json.dumps({
            "choices": [{
                "delta": {
                    "tool_calls": [
                        {"index": 0},
                        {"index": 1, "function": {"name": "f"}},
                    ]
                },
                "finish_reason": None,
            }],
        })
        chunk = _parse_gateway_stream_line(line)
        assert chunk is not None
        assert chunk.tool_calls is not None
        assert len(chunk.tool_calls) == 2
        assert chunk.tool_calls[0].name == ""
        assert chunk.tool_calls[0].arguments == ""
        assert chunk.tool_calls[1].name == "f"

    def test_streamed_arguments_fragments_concatenate(self):
        frag1 = _parse_gateway_stream_line("data: " + json.dumps({
            "choices": [{
                "delta": {
                    "tool_calls": [
                        {"index": 0, "id": "c", "function": {"name": "f", "arguments": '{"a":'}},
                    ]
                },
                "finish_reason": None,
            }],
        }))
        frag2 = _parse_gateway_stream_line("data: " + json.dumps({
            "choices": [{
                "delta": {
                    "tool_calls": [
                        {"index": 0, "function": {"arguments": "1}"}},
                    ]
                },
                "finish_reason": "tool_calls",
            }],
        }))
        assert frag1 is not None and frag2 is not None
        merged = frag1 + frag2
        assert merged.tool_calls is not None
        assert len(merged.tool_calls) == 1
        assert merged.tool_calls[0].name == "f"
        assert merged.tool_calls[0].arguments == '{"a":1}'


class TestDisabledThinkingCompatibility:
    @staticmethod
    def _disabled_request_kwargs() -> dict:
        return {
            "extra_body": {
                "routing": "blue",
                "thinking": {"type": "disabled"},
            },
            "enable_thinking": False,
            "chat_template_kwargs": {
                "enable_thinking": False,
                "template": "keep",
            },
            "reasoning": {
                "enabled": False,
                "budget": 32,
            },
            "reasoning_effort": "off",
        }

    @pytest.mark.asyncio
    async def test_invoke_retries_without_disabled_thinking_on_1210_and_caches_by_model(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(
            _unsupported_disabled_thinking_error(),
            _response("fallback"),
            _response("cached"),
            _response("other"),
        )

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            result = await client.invoke("hello", **self._disabled_request_kwargs())
            cached_result = await client.invoke("hello again", **self._disabled_request_kwargs())
            other_result = await client.invoke(
                "hello other",
                model="other-model",
                **self._disabled_request_kwargs(),
            )

        assert result.content == "fallback"
        assert cached_result.content == "cached"
        assert other_result.content == "other"
        assert sdk_client.chat.completions.create.call_count == 4

        first_call = sdk_client.chat.completions.create.call_args_list[0].kwargs
        retry_call = sdk_client.chat.completions.create.call_args_list[1].kwargs
        cached_call = sdk_client.chat.completions.create.call_args_list[2].kwargs
        other_model_call = sdk_client.chat.completions.create.call_args_list[3].kwargs

        assert first_call["extra_body"] == {
            "routing": "blue",
            "thinking": {"type": "disabled"},
        }
        assert first_call["enable_thinking"] is False
        assert first_call["chat_template_kwargs"]["enable_thinking"] is False
        assert first_call["reasoning"]["enabled"] is False
        assert first_call["reasoning_effort"] == "off"

        for call in (retry_call, cached_call):
            assert call["model"] == "MiniMax-M3"
            assert call["extra_body"] == {"routing": "blue"}
            assert "enable_thinking" not in call
            assert call["chat_template_kwargs"] == {"template": "keep"}
            assert call["reasoning"] == {"budget": 32}
            assert "reasoning_effort" not in call

        assert other_model_call["model"] == "other-model"
        assert other_model_call["extra_body"] == {
            "routing": "blue",
            "thinking": {"type": "disabled"},
        }
        assert other_model_call["enable_thinking"] is False

    @pytest.mark.asyncio
    async def test_stream_retries_without_disabled_thinking_on_1210(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(
            _unsupported_disabled_thinking_error(),
            _stream_response_with_finish("a", "b"),
        )

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            chunks = [chunk.content async for chunk in client.stream("hello", **self._disabled_request_kwargs())]

        assert chunks == ["a", "b"]
        assert sdk_client.chat.completions.create.call_count == 2
        retry_call = sdk_client.chat.completions.create.call_args_list[1].kwargs
        assert retry_call["extra_body"] == {"routing": "blue"}
        assert "enable_thinking" not in retry_call
        assert retry_call["chat_template_kwargs"] == {"template": "keep"}
        assert retry_call["reasoning"] == {"budget": 32}
        assert "reasoning_effort" not in retry_call

    @pytest.mark.asyncio
    async def test_supported_disabled_thinking_request_is_sent_once_unchanged(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(_response("ok"))

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            result = await client.invoke("hello", **self._disabled_request_kwargs())

        assert result.content == "ok"
        assert sdk_client.chat.completions.create.call_count == 1
        sent_call = sdk_client.chat.completions.create.call_args.kwargs
        assert sent_call["extra_body"] == {
            "routing": "blue",
            "thinking": {"type": "disabled"},
        }
        assert sent_call["enable_thinking"] is False
        assert sent_call["chat_template_kwargs"]["enable_thinking"] is False
        assert sent_call["reasoning"]["enabled"] is False
        assert sent_call["reasoning_effort"] == "off"

    @pytest.mark.parametrize(
        ("request_kwargs", "error"),
        [
            (
                {"extra_body": {"routing": "blue"}},
                _unsupported_disabled_thinking_error(),
            ),
            (
                _disabled_request_kwargs.__func__(),
                _OpenAIStyleError(
                    "Unauthorized",
                    status_code=401,
                    body={"error": {"code": "1210", "message": "不支持关闭思考"}},
                ),
            ),
            (
                _disabled_request_kwargs.__func__(),
                _OpenAIStyleError(
                    "Rate limited",
                    status_code=429,
                    body={"error": {"code": "1210", "message": "不支持关闭思考"}},
                ),
            ),
            (
                _disabled_request_kwargs.__func__(),
                TimeoutError("timed out"),
            ),
            (
                _disabled_request_kwargs.__func__(),
                _OpenAIStyleError(
                    "Server error",
                    status_code=500,
                    body={"error": {"code": "1210", "message": "不支持关闭思考"}},
                ),
            ),
            (
                _disabled_request_kwargs.__func__(),
                # Unrelated 400 must not trigger thinking fallback; sampling
                # fallback is covered by TestSamplingParamCompatibility.
                _OpenAIStyleError("Bad request: invalid max_tokens", status_code=400),
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_non_compatibility_errors_do_not_retry(self, request_kwargs, error):
        client = _make_client()
        sdk_client = _mock_sdk_client(error)

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with pytest.raises(BaseError):
                await client.invoke("hello", **request_kwargs)

        assert sdk_client.chat.completions.create.call_count == 1

    @pytest.mark.asyncio
    async def test_fallback_failure_is_not_retried_again(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(
            _unsupported_disabled_thinking_error(),
            _OpenAIStyleError("fallback failed", status_code=400),
        )

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with pytest.raises(BaseError) as exc_info:
                await client.invoke("hello", **self._disabled_request_kwargs())

        assert "fallback failed" in str(exc_info.value)
        assert sdk_client.chat.completions.create.call_count == 2

        # A failed compatibility retry must not poison subsequent requests.
        assert "minimax-m3" not in client._models_rejecting_disabled_thinking

    @pytest.mark.asyncio
    async def test_unrelated_1210_text_and_offset_do_not_trigger_fallback(self):
        client = _make_client()
        error = _OpenAIStyleError(
            "Bad request 12100: reasoning offset is invalid",
            status_code=400,
        )
        sdk_client = _mock_sdk_client(error)

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with pytest.raises(BaseError):
                await client.invoke("hello", **self._disabled_request_kwargs())

        assert sdk_client.chat.completions.create.call_count == 1
        assert "minimax-m3" not in client._models_rejecting_disabled_thinking

    def test_hostile_exception_string_does_not_mask_original_error(self):
        client = _make_client()

        class _HostileError(Exception):
            def __str__(self):
                raise RuntimeError("broken __str__")

        assert client._is_disabled_thinking_rejection(_HostileError()) is False

        error = _OpenAIStyleError("bad request", status_code=400)

        class _HostileMapping(dict):
            def items(self):
                raise RuntimeError("broken items")

        error.body = _HostileMapping()
        assert client._is_disabled_thinking_rejection(error) is False

    @pytest.mark.asyncio
    async def test_affinity_stream_retries_before_output_and_caches_after_success(self):
        client = _make_client()
        calls = []

        async def _fake_stream(params, *, timeout=None):
            calls.append(params)
            if len(calls) == 1:
                raise _unsupported_disabled_thinking_error()
            yield AssistantMessageChunk(content="fallback")

        with patch.object(client, "_iter_affinity_gateway_stream", new=_fake_stream):
            chunks = [chunk.content async for chunk in (
                client._iter_affinity_gateway_stream_with_disabled_thinking_fallback(
                    {"model": "MiniMax-M3", **self._disabled_request_kwargs()},
                )
            )]

        assert chunks == ["fallback"]
        assert len(calls) == 2
        assert calls[0]["reasoning_effort"] == "off"
        assert "reasoning_effort" not in calls[1]
        assert "MiniMax-M3" in client._models_rejecting_disabled_thinking

    @pytest.mark.asyncio
    async def test_affinity_stream_does_not_retry_after_emitting_output(self):
        client = _make_client()

        async def _partial_stream(params, *, timeout=None):
            yield AssistantMessageChunk(content="partial")
            raise _unsupported_disabled_thinking_error()

        with patch.object(client, "_iter_affinity_gateway_stream", new=_partial_stream):
            with pytest.raises(_OpenAIStyleError):
                _ = [chunk async for chunk in client._iter_affinity_gateway_stream_with_disabled_thinking_fallback(
                    {"model": "MiniMax-M3", **self._disabled_request_kwargs()},
                )]

        assert "minimax-m3" not in client._models_rejecting_disabled_thinking


def _invalid_temperature_error() -> _OpenAIStyleError:
    return _OpenAIStyleError(
        "Error code: 400 - {'error': {'message': "
        "'invalid temperature: only 1 is allowed for this model'}}",
        status_code=400,
        body={
            "error": {
                "message": "invalid temperature: only 1 is allowed for this model",
            }
        },
    )


def _invalid_top_p_error() -> _OpenAIStyleError:
    return _OpenAIStyleError(
        "Error code: 400 - {'error': {'message': 'invalid top_p: not allowed'}}",
        status_code=400,
        body={"error": {"message": "invalid top_p: not allowed"}},
    )


class TestSamplingParamCompatibility:
    """Sampling-param rejection fallback (temperature / top_p), process-wide cache."""

    def setup_method(self) -> None:
        OpenAIModelClient._MODELS_REJECTING_SAMPLING.clear()
        OpenAIModelClient._SAMPLING_ALLOWED_VALUES.clear()

    def teardown_method(self) -> None:
        OpenAIModelClient._MODELS_REJECTING_SAMPLING.clear()
        OpenAIModelClient._SAMPLING_ALLOWED_VALUES.clear()

    @staticmethod
    def _expected_cache_key(client: OpenAIModelClient) -> tuple[str, str]:
        key = client._sampling_cache_key({"model": client.model_config.model_name})
        assert key is not None
        return key

    @pytest.mark.asyncio
    async def test_invoke_retries_without_temperature_and_caches_by_api_base_model(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(
            _invalid_temperature_error(),
            _response("fallback"),
            _response("cached"),
        )

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            result = await client.invoke("hello")
            cached_result = await client.invoke("hello again")

        assert result.content == "fallback"
        assert cached_result.content == "cached"
        assert sdk_client.chat.completions.create.call_count == 3

        first_call = sdk_client.chat.completions.create.call_args_list[0].kwargs
        retry_call = sdk_client.chat.completions.create.call_args_list[1].kwargs
        cached_call = sdk_client.chat.completions.create.call_args_list[2].kwargs

        assert first_call["temperature"] == 0.95
        assert retry_call["temperature"] == 1.0
        assert "top_p" not in retry_call
        assert cached_call["temperature"] == 1.0
        assert "top_p" not in cached_call
        assert (
            OpenAIModelClient._SAMPLING_ALLOWED_VALUES[self._expected_cache_key(client)] == 1.0
        )

    @pytest.mark.asyncio
    async def test_stream_retries_without_temperature(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(
            _invalid_temperature_error(),
            _stream_response_with_finish("a", "b"),
        )

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            chunks = [chunk.content async for chunk in client.stream("hello")]

        assert chunks == ["a", "b"]
        assert sdk_client.chat.completions.create.call_count == 2
        retry_call = sdk_client.chat.completions.create.call_args_list[1].kwargs
        assert retry_call["temperature"] == 1.0
        assert "top_p" not in retry_call

    @pytest.mark.asyncio
    async def test_cache_is_process_wide_across_new_client_instances(self):
        first = _make_client()
        sdk_first = _mock_sdk_client(_invalid_temperature_error(), _response("fallback"))
        with patch.object(first, "_create_async_openai_client", return_value=sdk_first):
            await first.invoke("hello")

        second = _make_client()
        sdk_second = _mock_sdk_client(_response("cached"))
        with patch.object(second, "_create_async_openai_client", return_value=sdk_second):
            result = await second.invoke("hello again")

        assert result.content == "cached"
        assert sdk_second.chat.completions.create.call_count == 1
        assert sdk_second.chat.completions.create.call_args.kwargs["temperature"] == 1.0

    @pytest.mark.asyncio
    async def test_top_p_rejection_also_strips_sampling_params(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(_invalid_top_p_error(), _response("ok"))

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            result = await client.invoke("hello", top_p=0.9)

        assert result.content == "ok"
        assert sdk_client.chat.completions.create.call_count == 2
        retry_call = sdk_client.chat.completions.create.call_args_list[1].kwargs
        # top_p 被拒的文案不含唯一温度值，解析不出 -> 沿用删参策略
        assert "temperature" not in retry_call
        assert "top_p" not in retry_call

    @pytest.mark.asyncio
    async def test_explicit_temperature_zero_with_disabled_thinking_extra_body(self):
        """Image-probe style: temperature=0 + thinking off; only sampling is stripped."""
        client = _make_client()
        sdk_client = _mock_sdk_client(_invalid_temperature_error(), _response("ok"))
        request_kwargs = {
            "temperature": 0,
            "extra_body": {
                "routing": "blue",
                "thinking": {"type": "disabled"},
            },
            "enable_thinking": False,
        }

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            result = await client.invoke("probe", **request_kwargs)

        assert result.content == "ok"
        assert sdk_client.chat.completions.create.call_count == 2
        first_call = sdk_client.chat.completions.create.call_args_list[0].kwargs
        retry_call = sdk_client.chat.completions.create.call_args_list[1].kwargs
        assert first_call["temperature"] == 0
        assert first_call["extra_body"] == {
            "routing": "blue",
            "thinking": {"type": "disabled"},
        }
        assert retry_call["temperature"] == 1.0
        assert "top_p" not in retry_call
        assert retry_call["extra_body"] == {
            "routing": "blue",
            "thinking": {"type": "disabled"},
        }
        assert retry_call["enable_thinking"] is False

    @pytest.mark.parametrize(
        "error",
        [
            _OpenAIStyleError("Bad request: invalid max_tokens", status_code=400),
            _OpenAIStyleError("Unauthorized", status_code=401),
            _OpenAIStyleError("Forbidden", status_code=403),
            _OpenAIStyleError("Timed out", status_code=408),
            _OpenAIStyleError("Rate limited", status_code=429),
            _OpenAIStyleError("Server error", status_code=500),
        ],
    )
    @pytest.mark.asyncio
    async def test_non_sampling_errors_do_not_retry(self, error):
        client = _make_client()
        sdk_client = _mock_sdk_client(error)

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with pytest.raises(BaseError):
                await client.invoke("hello")

        assert sdk_client.chat.completions.create.call_count == 1
        assert OpenAIModelClient._MODELS_REJECTING_SAMPLING == set()

    @pytest.mark.asyncio
    async def test_sampling_fallback_failure_is_not_retried_again(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(
            _invalid_temperature_error(),
            _OpenAIStyleError("fallback failed", status_code=400),
        )

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with pytest.raises(BaseError) as exc_info:
                await client.invoke("hello")

        assert "fallback failed" in str(exc_info.value)
        assert sdk_client.chat.completions.create.call_count == 2
        assert OpenAIModelClient._MODELS_REJECTING_SAMPLING == set()

    @pytest.mark.asyncio
    async def test_no_sampling_params_in_request_still_pins_parsed_value(self):
        """请求体没有采样字段时，只要报错里给了唯一值就应补发。

        temperature 默认 None 后这是常态：要求固定值的端点可能连「省略」也拒绝，
        因此不能因为「没有字段可删」就放弃恢复。
        """
        client = _make_client()
        params = {"model": "MiniMax-M3", "messages": [{"role": "user", "content": "hi"}]}
        error = _invalid_temperature_error()
        retry = client._retry_params_without_sampling(params, error)
        assert retry is not None
        assert retry["temperature"] == 1.0

    @pytest.mark.asyncio
    async def test_no_sampling_params_and_unparsable_error_does_not_retry(self):
        """解析不出唯一值、又没有字段可删 -> 不重发（无处使劲）。"""
        client = _make_client()
        params = {"model": "MiniMax-M3", "messages": [{"role": "user", "content": "hi"}]}
        error = _OpenAIStyleError("400 unsupported parameter: temperature", status_code=400)
        assert client._retry_params_without_sampling(params, error) is None

    def test_thinking_rejection_still_preferred_over_sampling(self):
        client = _make_client()
        error = _unsupported_disabled_thinking_error()
        params = {
            "model": "MiniMax-M3",
            "temperature": 0.95,
            "extra_body": {"thinking": {"type": "disabled"}},
            "enable_thinking": False,
        }
        thinking_retry = client._retry_params_without_disabled_thinking(params, error)
        assert thinking_retry is not None
        # Temperature rejection helpers must not claim a thinking-only 400.
        assert client._is_sampling_param_rejection(error) is False

    @staticmethod
    def _affinity_invalid_temperature_error() -> _AffinityGatewayHTTPError:
        return _AffinityGatewayHTTPError(
            400,
            '{"error":{"message":"invalid temperature: only 1 is allowed for this model"}}',
        )

    @pytest.mark.asyncio
    async def test_affinity_stream_retries_without_temperature_before_output(self):
        client = _make_client()
        calls = []

        async def _fake_stream(params, *, timeout=None):
            calls.append(params)
            if len(calls) == 1:
                raise self._affinity_invalid_temperature_error()
            yield AssistantMessageChunk(content="fallback")

        with patch.object(client, "_iter_affinity_gateway_stream", new=_fake_stream):
            chunks = [
                chunk.content
                async for chunk in client._iter_affinity_gateway_stream_with_disabled_thinking_fallback(
                    {"model": "MiniMax-M3", "temperature": 0.95},
                )
            ]

        assert chunks == ["fallback"]
        assert len(calls) == 2
        assert calls[0]["temperature"] == 0.95
        # 端点声明了唯一允许值 -> 重发改值而非删参
        assert calls[1]["temperature"] == 1.0
        assert "top_p" not in calls[1]
        assert (
            OpenAIModelClient._SAMPLING_ALLOWED_VALUES[self._expected_cache_key(client)] == 1.0
        )

    @pytest.mark.asyncio
    async def test_affinity_stream_cache_hit_skips_temperature_on_first_call(self):
        client = _make_client()
        OpenAIModelClient._MODELS_REJECTING_SAMPLING.add(self._expected_cache_key(client))
        calls = []

        async def _fake_stream(params, *, timeout=None):
            calls.append(params)
            yield AssistantMessageChunk(content="cached")

        with patch.object(client, "_iter_affinity_gateway_stream", new=_fake_stream):
            chunks = [
                chunk.content
                async for chunk in client._iter_affinity_gateway_stream_with_disabled_thinking_fallback(
                    {"model": "MiniMax-M3", "temperature": 0.95, "top_p": 0.9},
                )
            ]

        assert chunks == ["cached"]
        assert len(calls) == 1
        assert "temperature" not in calls[0]
        assert "top_p" not in calls[0]

    @pytest.mark.asyncio
    async def test_affinity_stream_does_not_retry_temperature_after_emitting_output(self):
        client = _make_client()

        async def _partial_stream(params, *, timeout=None):
            yield AssistantMessageChunk(content="partial")
            raise self._affinity_invalid_temperature_error()

        with patch.object(client, "_iter_affinity_gateway_stream", new=_partial_stream):
            with pytest.raises(_AffinityGatewayHTTPError):
                _ = [
                    chunk
                    async for chunk in client._iter_affinity_gateway_stream_with_disabled_thinking_fallback(
                        {"model": "MiniMax-M3", "temperature": 0.95},
                    )
                ]

        assert OpenAIModelClient._MODELS_REJECTING_SAMPLING == set()


def test_deepseek_endpoint_profile_adds_reasoning_content_to_assistant_messages():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile="deepseek",
        api_key="sk-test-key",
        api_base="https://api.deepseek.com/v1",
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="deepseek-chat"), client_config)

    params = client._build_request_params(
        messages=[
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ],
        tools=None,
        temperature=None,
        top_p=None,
        model=None,
        stop=None,
        max_tokens=None,
        stream=False,
    )

    assert params["messages"][1]["reasoning_content"] == ""


def test_openai_none_auth_uses_placeholder_sdk_key():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile="ollama",
        api_base="http://localhost:11434/v1",
        auth_mode=LLMAuthMode.NoneAuth,
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="qwen2.5:7b"), client_config)

    assert client._resolved_api_key() == "EMPTY"


class _DashscopeImageResponse:

    status_code = 200
    output = {"choices": [{"message": {"content": [{"image": "https://example.test/out.png"}]}}]}


class _StubMultiModalConversation:

    call_params = None

    @classmethod
    def call(cls, **api_params):
        cls.call_params = api_params
        return _DashscopeImageResponse()


@pytest.mark.asyncio
async def test_dashscope_profile_generate_image_uses_native_multimodal_api(monkeypatch):
    import dashscope

    monkeypatch.setattr(dashscope, "MultiModalConversation", _StubMultiModalConversation)
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile="dashscope",
        api_key="sk-test-key",
        api_base="https://dashscope.aliyuncs.com",
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="wan2.6-image"), client_config)

    response = await client.generate_image(
        [UserMessage(content=[
            {"text": "turn this into watercolor"},
            {"image": "https://example.test/source.png"},
            {"image_url": {"url": "https://example.test/ref.png"}},
        ])],
        negative_prompt="blurry",
        seed=42,
        watermark=True,
    )

    api_params = _StubMultiModalConversation.call_params
    assert api_params["messages"] == [{"role": "user", "content": [
        {"text": "turn this into watercolor"},
        {"image": "https://example.test/source.png"},
        {"image": "https://example.test/ref.png"},
    ]}]
    assert api_params["negative_prompt"] == "blurry"
    assert api_params["seed"] == 42
    assert api_params["watermark"] is True
    assert api_params["prompt_extend"] is True
    assert api_params["result_format"] == "message"
    assert response.images == ["https://example.test/out.png"]


@pytest.mark.asyncio
async def test_dashscope_profile_generate_image_requires_dashscope_profile():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile="vllm",
        api_key="sk-test-key",
        api_base="https://example.test/v1",
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="qwen-image"), client_config)

    with pytest.raises(BaseError):
        await client.generate_image([UserMessage(content="a cat")], seed=42, watermark=True)


@pytest.mark.parametrize(
    "content",
    [
        [{"text": "prompt", "extra": "ignored"}],
        [{"text": "prompt"}, {"image": "https://example.test/a.png", "extra": "ignored"}],
        [{"text": "prompt"}, {"image_url": {"url": ""}}],
        [{"text": "prompt"}, {"type": "image", "image": "https://example.test/a.png"}],
    ],
)
@pytest.mark.asyncio
async def test_dashscope_profile_rejects_invalid_image_generation_content(content):
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile="dashscope",
        api_key="sk-test-key",
        api_base="https://dashscope.aliyuncs.com",
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="wan2.6-image"), client_config)

    with pytest.raises(BaseError):
        await client.generate_image([UserMessage(content=content)])


@pytest.mark.parametrize(
    ("voice", "language_type"),
    [
        ("UnknownVoice", "Auto"),
        ("Cherry", "UnknownLanguage"),
    ],
)
def test_dashscope_profile_rejects_invalid_speech_params(voice, language_type):
    with pytest.raises(BaseError):
        OpenAIModelClient._validate_dashscope_speech_params(
            voice=voice,
            language_type=language_type,
        )


@pytest.mark.parametrize(
    ("img_url", "size", "resolution"),
    [
        ("https://example.test/a.png", "1280*720", None),
        (None, None, "720P"),
    ],
)
def test_dashscope_profile_rejects_mismatched_video_size_params(img_url, size, resolution):
    with pytest.raises(BaseError):
        OpenAIModelClient._validate_dashscope_video_params(
            img_url=img_url,
            size=size,
            resolution=resolution,
        )


def test_openrouter_profile_adds_prompt_cache_markers_on_openai_client():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile="openrouter",
        api_key="sk-test-key",
        api_base="https://openrouter.ai/api/v1",
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="anthropic/claude-sonnet-4"), client_config)

    params = client._build_request_params(
        messages=[{"role": "user", "content": "hello"}],
        tools=[{"type": "function", "function": {"name": "search", "parameters": {}}}],
        temperature=None,
        top_p=None,
        model=None,
        stop=None,
        max_tokens=None,
        stream=False,
    )

    assert params["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert params["tools"][0]["cache_control"] == {"type": "ephemeral"}


def test_kv_release_fields_move_to_extra_body_for_openai_sdk():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        api_key="sk-test-key",
        api_base="https://example.test/v1",
        extensions={"kv_cache": {"mode": "release"}},
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="qwen"), client_config)

    params = client._build_request_params(
        messages=[{"role": "user", "content": "hello"}],
        tools=None,
        temperature=None,
        top_p=None,
        model=None,
        stop=None,
        max_tokens=None,
        stream=False,
        session_id="session-1",
        enable_cache_sharing=True,
    )
    client._move_openai_extra_body_extensions(params)

    assert params["extra_body"]["cache_salt"] == "session-1"
    assert params["extra_body"]["cache_sharing"] is True
    assert "cache_salt" not in params


def test_kv_affinity_agent_hint_moves_to_extra_body_for_openai_sdk():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        api_base="https://example.test/v1",
        auth_mode=LLMAuthMode.CustomHeaders,
        extensions={"kv_cache": {"mode": "affinity"}},
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="qwen"), client_config)

    params = client._build_request_params(
        messages=[{"role": "user", "content": "hello"}],
        tools=None,
        temperature=None,
        top_p=None,
        model=None,
        stop=None,
        max_tokens=None,
        stream=False,
        session_id="child",
        parent_session_id="parent",
    )
    client._move_openai_extra_body_extensions(params)

    assert params["extra_body"]["agent_hint"] == {
        "session_id": "child",
        "parent_session_id": "parent",
    }
    assert "agent_hint" not in params


def test_kv_custom_field_names_reach_extra_body_for_openai_sdk():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        api_key="sk-test-key",
        api_base="https://example.test/v1",
        extensions={"kv_cache": {
            "mode": "release",
            "session_field": "x-cache-salt",
            "enable_cache_sharing_field": "x-cache-sharing",
        }},
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="qwen"), client_config)

    params = client._build_request_params(
        messages=[{"role": "user", "content": "hello"}],
        tools=None,
        temperature=None,
        top_p=None,
        model=None,
        stop=None,
        max_tokens=None,
        stream=False,
        session_id="session-1",
        enable_cache_sharing=True,
    )
    client._move_openai_extra_body_extensions(params)

    assert params["extra_body"]["x-cache-salt"] == "session-1"
    assert params["extra_body"]["x-cache-sharing"] is True
    assert "x-cache-salt" not in params
    assert "x-cache-sharing" not in params


def test_kv_affinity_custom_field_name_reaches_extra_body_for_openai_sdk():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        api_key="sk-test-key",
        api_base="https://example.test/v1",
        extensions={"kv_cache": {"mode": "affinity", "affinity_field": "x-agent-hint"}},
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="qwen"), client_config)

    params = client._build_request_params(
        messages=[{"role": "user", "content": "hello"}],
        tools=None,
        temperature=None,
        top_p=None,
        model=None,
        stop=None,
        max_tokens=None,
        stream=False,
        session_id="child",
        parent_session_id="parent",
    )
    client._move_openai_extra_body_extensions(params)

    assert params["extra_body"]["x-agent-hint"] == {
        "session_id": "child",
        "parent_session_id": "parent",
    }
    assert "x-agent-hint" not in params


def _make_affinity_client() -> OpenAIModelClient:
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        api_key="sk-test-key",
        api_base="https://example.test/v1",
        extensions={"kv_cache": {"mode": "affinity"}},
        verify_ssl=False,
    )
    return OpenAIModelClient(ModelRequestConfig(model="qwen"), client_config)


@pytest.mark.asyncio
async def test_kv_affinity_evict_messages_window_reaches_request_params():
    client = _make_affinity_client()

    captured: dict = {}

    class _FakeCompletions:
        async def create(self, **kwargs):
            captured.update(kwargs)

    class _FakeChat:
        completions = _FakeCompletions()

    class _FakeAsyncClient:
        chat = _FakeChat()

        async def close(self):
            return None

    client._create_async_openai_client = lambda timeout=None: _FakeAsyncClient()

    old_messages = [{"role": "user", "content": "stale context"}]
    evicted = await client.evict_kvc(
        session_id="child",
        parent_session_id="parent",
        target="messages",
        messages=old_messages,
        msg_start=0,
        msg_end=1,
    )

    assert evicted is True
    assert captured["messages"] == old_messages
    agent_hint = captured["extra_body"]["agent_hint"]
    edits = agent_hint["context_management"]["edits"]
    assert edits == [{"type": "evict", "target": "messages", "start": 0, "end": 1}]


@pytest.mark.asyncio
async def test_kv_affinity_evict_session_target_keeps_empty_messages():
    client = _make_affinity_client()

    captured: dict = {}

    class _FakeCompletions:
        async def create(self, **kwargs):
            captured.update(kwargs)

    class _FakeChat:
        completions = _FakeCompletions()

    class _FakeAsyncClient:
        chat = _FakeChat()

        async def close(self):
            return None

    client._create_async_openai_client = lambda timeout=None: _FakeAsyncClient()

    evicted = await client.evict_kvc(session_id="child", parent_session_id="parent")

    assert evicted is True
    assert captured["messages"] == []
    edits = captured["extra_body"]["agent_hint"]["context_management"]["edits"]
    assert edits == [{"type": "evict", "target": "session"}]


@pytest.mark.asyncio
async def test_kv_affinity_evict_messages_target_requires_messages():
    client = _make_affinity_client()

    with pytest.raises(BaseError):
        await client.evict_kvc(
            session_id="child",
            parent_session_id="parent",
            target="messages",
            messages=None,
            msg_start=0,
            msg_end=1,
        )


def test_non_openrouter_profile_passes_request_level_attribution_headers_through():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile="vllm",
        api_key="sk-test-key",
        api_base="https://example.test/v1",
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="qwen"), client_config)

    headers = client._build_request_headers(
        {"Authorization": "Bearer sk-test-key"},
        {"http-referer": "https://example.test/app", "X-Custom": "keep"},
    )

    assert headers["http-referer"] == "https://example.test/app"
    assert headers["X-Custom"] == "keep"
    assert headers["Authorization"] == "Bearer sk-test-key"


def test_openrouter_profile_still_drops_request_level_attribution_headers():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile="openrouter",
        api_key="sk-test-key",
        api_base="https://openrouter.ai/api/v1",
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="anthropic/claude-sonnet-4"), client_config)

    headers = client._build_request_headers(
        {"Authorization": "Bearer sk-test-key"},
        {
            "http-referer": "https://example.test/app",
            "X-Openrouter-Title": "my-app",
            "X-Custom": "keep",
        },
    )

    assert "http-referer" not in headers
    assert "x-openrouter-title" not in headers
    assert headers["X-Custom"] == "keep"
    assert headers["Authorization"] == "Bearer sk-test-key"


def test_maas_profile_injects_x_span_id_per_request():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile="maas",
        api_key="sk-test-key",
        api_base="https://api.modelarts-maas.com/v1",
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="test-model"), client_config)

    first = client._build_request_headers(
        {"Authorization": "Bearer sk-test-key"},
        {"X-Custom": "keep"},
    )
    second = client._build_request_headers(
        {"Authorization": "Bearer sk-test-key"},
        {"X-Custom": "keep"},
    )

    assert first["X-Custom"] == "keep"
    assert first["Authorization"] == "Bearer sk-test-key"
    assert first["x-span-id"] and len(first["x-span-id"]) == 32
    assert second["x-span-id"] != first["x-span-id"]


def test_maas_profile_transform_replaces_request_level_x_span_id():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile="maas",
        api_key="sk-test-key",
        api_base="https://api.modelarts-maas.com/v1",
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="test-model"), client_config)

    headers = client._build_request_headers({}, {"x-span-id": "caller-provided"})

    assert headers["x-span-id"] != "caller-provided"


def test_plain_openai_profile_does_not_inject_x_span_id():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        api_key="sk-test-key",
        api_base="https://example.test/v1",
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="test-model"), client_config)

    headers = client._build_request_headers(
        {"Authorization": "Bearer sk-test-key"},
        {"X-Custom": "keep"},
    )

    assert "x-span-id" not in headers


class _Delta:
    """Lightweight stand-in for an OpenAI SDK delta/message object."""

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class TestExtractReasoningContent:

    def test_reasoning_details_with_text_returns_text(self):
        delta = _Delta(reasoning_details=[{"text": "thinking..."}])
        assert OpenAIModelClient._extract_reasoning_content(delta) == "thinking..."

    def test_empty_reasoning_details_falls_back_to_reasoning_content(self):
        delta = _Delta(reasoning_details=[], reasoning_content="fallback")
        assert OpenAIModelClient._extract_reasoning_content(delta) == "fallback"

    def test_reasoning_details_first_item_missing_text_falls_back(self):
        delta = _Delta(reasoning_details=[{"no_text": "..."}], reasoning_content="fallback")
        assert OpenAIModelClient._extract_reasoning_content(delta) == "fallback"

    def test_missing_reasoning_details_falls_back_to_reasoning_content(self):
        delta = _Delta(reasoning_content="only reasoning")
        assert OpenAIModelClient._extract_reasoning_content(delta) == "only reasoning"

    def test_missing_reasoning_details_falls_back_to_reasoning_attr(self):
        delta = _Delta(reasoning="ollama style")
        assert OpenAIModelClient._extract_reasoning_content(delta) == "ollama style"

    def test_reasoning_details_first_item_non_dict_does_not_raise(self):
        delta = _Delta(reasoning_details=["bare-string-item"], reasoning_content="fallback")
        assert OpenAIModelClient._extract_reasoning_content(delta) == "fallback"

    def test_no_reasoning_fields_returns_none(self):
        delta = _Delta()
        assert OpenAIModelClient._extract_reasoning_content(delta) is None

    def test_falls_back_to_reasoning_token_text(self):
        delta = _Delta(reasoning_token_text="gateway think")
        assert OpenAIModelClient._extract_reasoning_content(delta) == "gateway think"

    def test_reasoning_details_text_empty_falls_back(self):
        delta = _Delta(reasoning_details=[{"text": ""}], reasoning_content="fallback")
        assert OpenAIModelClient._extract_reasoning_content(delta) == "fallback"


class TestLeakedControlTokens:
    """openpangu via modelgw leaked ``<|message_end|>`` into reasoning (E-1207-0910-aafe)."""

    def test_parse_stream_chunk_strips_leaked_control_token(self):
        """Stream chunks drop the leaked token."""
        client = _make_client()

        class _Choice:
            finish_reason = "stop"
            delta = _Delta(content=None, reasoning_content="证据清单：\n-<|message_end|>", tool_calls=None)
            logprobs = None
            token_ids = None

        class _Chunk:
            choices = [_Choice()]
            usage = None
            id = "chatcmpl-test"
            model = "openpangu-2.1-pro"
            prompt_token_ids = None
            system_fingerprint = None
            service_tier = None

        parsed = client._parse_stream_chunk(_Chunk())
        assert parsed is not None
        assert parsed.reasoning_content == "证据清单：\n-"
        assert parsed.content == ""

    @pytest.mark.asyncio
    async def test_parse_response_strips_before_output_parser(self):
        """Non-stream responses drop the token too, before the output parser reads content."""
        client = _make_client()
        message = _Delta(
            content='{"answer": 1}<|message_end|>',
            reasoning_content="think<|message_end|>",
            tool_calls=None,
        )
        response = _Delta(
            choices=[_Delta(message=message, finish_reason="stop", logprobs=None)],
            usage=None,
            id="chatcmpl-test",
            model="openpangu-2.1-pro",
        )
        parser = MagicMock()
        parser.parse = AsyncMock(side_effect=lambda text: text)

        parsed = await client._parse_response(response, parser)

        assert parsed.content == '{"answer": 1}'
        assert parsed.reasoning_content == "think"
        parser.parse.assert_awaited_once_with('{"answer": 1}')


class TestNormalizeMissingFinishReason:
    """Gateway-cut normalization helpers (#6101): a stream ending without any
    finish_reason is normalized so downstream truncation machinery engages."""

    @staticmethod
    def _msg(finish_reason, tool_calls=None):
        return _Obj(finish_reason=finish_reason, tool_calls=tool_calls, content="x")

    @pytest.mark.parametrize("finish_reason", ["stop", "length", "tool_calls", "content_filter"])
    def test_real_values_pass_through(self, finish_reason):
        normalized, detail = _normalize_missing_finish_reason(self._msg(finish_reason))
        assert normalized == finish_reason
        assert detail is None

    @pytest.mark.parametrize("missing", [None, "", "null"])
    def test_missing_values_normalize_to_length(self, missing):
        normalized, detail = _normalize_missing_finish_reason(self._msg(missing))
        assert normalized == "length"
        assert detail == "gateway_cut"

    def test_missing_with_tool_calls_normalizes_to_tool_calls(self):
        # cut before any arguments streamed: tool turn, not text truncation
        normalized, detail = _normalize_missing_finish_reason(
            self._msg(None, tool_calls=[_Obj(id="t1")])
        )
        assert normalized == "tool_calls"
        assert detail == "gateway_cut"

    def test_missing_with_truncated_arguments_falls_back_to_length(self):
        # gateway cut mid-arguments: the fragment must NOT become "tool_calls"
        # (downstream bracket-repair would silently complete and execute it)
        normalized, detail = _normalize_missing_finish_reason(
            self._msg(None, tool_calls=[_Obj(id="t1", name="write", arguments='{"tasks":["a","b"')])
        )
        assert normalized == "length"
        assert detail == "gateway_cut"

    def test_missing_with_complete_arguments_normalizes_to_tool_calls(self):
        normalized, detail = _normalize_missing_finish_reason(
            self._msg(None, tool_calls=[_Obj(id="t1", name="write", arguments='{"tasks":["a"]}')])
        )
        assert normalized == "tool_calls"
        assert detail == "gateway_cut"

    def test_missing_with_empty_arguments_counts_as_complete(self):
        # nothing streamed for the arguments: not a truncation fragment
        normalized, detail = _normalize_missing_finish_reason(
            self._msg(None, tool_calls=[_Obj(id="t1", name="ping", arguments="  ")])
        )
        assert normalized == "tool_calls"
        assert detail == "gateway_cut"

    def test_missing_with_one_truncated_call_among_complete_ones_falls_back(self):
        normalized, detail = _normalize_missing_finish_reason(
            self._msg(None, tool_calls=[
                _Obj(id="t1", name="ok", arguments='{"a":1}'),
                _Obj(id="t2", name="cut", arguments='{"b":'),
            ])
        )
        assert normalized == "length"
        assert detail == "gateway_cut"

    def test_missing_with_dict_shaped_tool_calls_checks_nested_arguments(self):
        truncated, _ = _normalize_missing_finish_reason(
            self._msg(None, tool_calls=[{"function": {"name": "write", "arguments": '{"tasks":["a","b"'}}])
        )
        assert truncated == "length"
        complete, _ = _normalize_missing_finish_reason(
            self._msg(None, tool_calls=[{"function": {"name": "write", "arguments": '{"tasks":["a"]}'}}])
        )
        assert complete == "tool_calls"

    def test_switch_defaults_to_enabled(self, monkeypatch):
        monkeypatch.delenv("OPENJIUWEN_FINISH_REASON_NORMALIZE", raising=False)
        assert _finish_reason_normalize_enabled() is True

    @pytest.mark.parametrize("value", ["false", "0", "no", "off", "OFF", " False "])
    def test_switch_env_disable_values(self, monkeypatch, value):
        monkeypatch.setenv("OPENJIUWEN_FINISH_REASON_NORMALIZE", value)
        assert _finish_reason_normalize_enabled() is False

    def test_switch_env_explicit_true(self, monkeypatch):
        monkeypatch.setenv("OPENJIUWEN_FINISH_REASON_NORMALIZE", "true")
        assert _finish_reason_normalize_enabled() is True


def _stream_response_missing_finish(*contents: str):
    """SDK-style chunks with content but never a finish_reason (gateway cut)."""

    async def gen():
        for content in contents:
            yield _stream_chunk(content)

    return gen()


def _stream_response_with_finish(*contents: str, finish_reason: str = "stop"):
    async def gen():
        last = len(contents) - 1
        for i, content in enumerate(contents):
            fr = finish_reason if i == last else None
            yield _stream_chunk(content, finish_reason=fr)

    return gen()


async def _accumulate(chunks):
    """Mirror consumer accumulation (llm_controller / react_agent use __add__)."""
    acc = None
    for chunk in chunks:
        acc = chunk if acc is None else acc + chunk
    return acc


class TestStreamMissingFinishReasonNormalization:
    @pytest.mark.asyncio
    async def test_missing_finish_reason_normalizes_to_length(self, monkeypatch):
        monkeypatch.delenv("OPENJIUWEN_FINISH_REASON_NORMALIZE", raising=False)
        client = _make_client()
        sdk_client = _mock_sdk_client(_stream_response_missing_finish("a", "b"))

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            chunks = [chunk async for chunk in client.stream("hello")]

        # correction chunk is content-free and carries the normalized state
        assert [c.content for c in chunks] == ["a", "b", ""]
        assert chunks[-1].finish_reason == "length"
        assert chunks[-1].metadata.get("finish_reason_detail") == "gateway_cut"

        acc = await _accumulate(chunks)
        assert acc.finish_reason == "length"
        assert acc.content == "ab"
        assert acc.metadata.get("finish_reason_detail") == "gateway_cut"

    @pytest.mark.asyncio
    async def test_real_finish_reason_not_touched(self, monkeypatch):
        monkeypatch.delenv("OPENJIUWEN_FINISH_REASON_NORMALIZE", raising=False)
        client = _make_client()
        sdk_client = _mock_sdk_client(_stream_response_with_finish("a", "b"))

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            chunks = [chunk async for chunk in client.stream("hello")]

        assert [c.content for c in chunks] == ["a", "b"]
        assert all(c.metadata.get("finish_reason_detail") is None for c in chunks)
        acc = await _accumulate(chunks)
        assert acc.finish_reason == "stop"
        assert acc.metadata.get("finish_reason_detail") is None

    @pytest.mark.asyncio
    async def test_switch_off_keeps_null_without_correction_chunk(self, monkeypatch):
        monkeypatch.setenv("OPENJIUWEN_FINISH_REASON_NORMALIZE", "false")
        client = _make_client()
        sdk_client = _mock_sdk_client(_stream_response_missing_finish("a", "b"))

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            chunks = [chunk async for chunk in client.stream("hello")]

        # no behavior change: no correction chunk, terminal state stays "null";
        # consumers therefore see no detail metadata either
        assert [c.content for c in chunks] == ["a", "b"]
        acc = await _accumulate(chunks)
        assert acc.finish_reason == "null"
        assert acc.metadata.get("finish_reason_detail") is None


class TestMemoryErrorAndSensitiveErrorLogging:

    @pytest.mark.asyncio
    async def test_stream_memory_error_respects_sensitive_and_preserves_type(self):
        from openjiuwen.core.common.logging import llm_logger

        client = _make_client()
        sdk_client = _mock_sdk_client(MemoryError(), MemoryError())
        prompt_sentinel = "secret prompt SENTINEL_7f3a"
        tool_sentinel = "secret_tool_SENTINEL"
        tools = [
            {
                "type": "function",
                "function": {"name": tool_sentinel, "parameters": {}},
            }
        ]

        def assert_sensitive_payload_not_logged() -> None:
            kwargs = mock_error.call_args.kwargs
            assert "messages" not in kwargs
            assert "tools" not in kwargs
            # Guard the actual logged payload, not just kwarg key names: a
            # positional arg, extra={...}, or f-string interpolation must also
            # fail this regression test.
            logged = repr(mock_error.call_args)
            assert prompt_sentinel not in logged
            assert tool_sentinel not in logged

        with (
            patch.object(client, "_create_async_openai_client", return_value=sdk_client),
            patch(
                "openjiuwen.core.common.security.user_config.UserConfig.is_sensitive",
                return_value=True,
            ),
            patch.object(llm_logger, "error") as mock_error,
        ):
            with pytest.raises(BaseError) as stream_exc_info:
                _ = [chunk async for chunk in client.stream(prompt_sentinel, tools=tools)]
            mock_error.assert_called_once()
            assert_sensitive_payload_not_logged()

            mock_error.reset_mock()
            with pytest.raises(BaseError) as invoke_exc_info:
                await client.invoke(prompt_sentinel, tools=tools)
            mock_error.assert_called_once()
            assert_sensitive_payload_not_logged()

        for exc_info in (stream_exc_info, invoke_exc_info):
            assert "MemoryError" in str(exc_info.value)
            assert isinstance(exc_info.value.__cause__, MemoryError)

    @pytest.mark.asyncio
    async def test_stream_build_request_params_memory_error_no_unbound_local(self):
        client = _make_client()

        with patch.object(client, "_build_request_params", side_effect=MemoryError()):
            with pytest.raises(BaseError) as stream_exc_info:
                _ = [chunk async for chunk in client.stream("hello")]
            with pytest.raises(BaseError) as invoke_exc_info:
                await client.invoke("hello")

        assert "MemoryError" in str(stream_exc_info.value)
        assert isinstance(stream_exc_info.value.__cause__, MemoryError)
        assert "MemoryError" in str(invoke_exc_info.value)
        assert isinstance(invoke_exc_info.value.__cause__, MemoryError)

    @pytest.mark.asyncio
    async def test_stream_logger_oom_does_not_mask_primary_error(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(MemoryError())

        with (
            patch.object(client, "_create_async_openai_client", return_value=sdk_client),
            patch(
                "openjiuwen.core.foundation.llm.model_clients.openai_model_client.llm_logger.error",
                side_effect=[MemoryError(), None],
            ) as mock_error,
        ):
            with pytest.raises(BaseError) as exc_info:
                _ = [chunk async for chunk in client.stream("hello")]

        assert "MemoryError" in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, MemoryError)
        assert mock_error.call_count == 2


class TestDynamicToolNamesKwargDroppedAtEntry:
    """_dynamic_tool_names is a callback-only kwarg (consumed by the observability
    handler before the client call). The client entry must drop it so no provider
    path — chat today, the Responses API mode later — can forward it as a request
    parameter."""

    @pytest.mark.asyncio
    async def test_invoke_drops_dynamic_tool_names_before_request_build(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(_response("ok"))

        captured: dict = {}
        original_build = client._build_request_params

        def _spy(**kwargs):
            captured.update(kwargs)
            return original_build(**kwargs)

        with (
            patch.object(client, "_create_async_openai_client", return_value=sdk_client),
            patch.object(client, "_build_request_params", side_effect=_spy),
        ):
            result = await client.invoke("hello", _dynamic_tool_names=["search_web"])

        assert result.content == "ok"
        assert "_dynamic_tool_names" not in captured
        assert "_dynamic_tool_names" not in sdk_client.chat.completions.create.call_args.kwargs

    @pytest.mark.asyncio
    async def test_stream_drops_dynamic_tool_names_before_request_build(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(_stream_response_with_finish("a"))

        captured: dict = {}
        original_build = client._build_request_params

        def _spy(**kwargs):
            captured.update(kwargs)
            return original_build(**kwargs)

        with (
            patch.object(client, "_create_async_openai_client", return_value=sdk_client),
            patch.object(client, "_build_request_params", side_effect=_spy),
        ):
            chunks = [chunk async for chunk in client.stream("hello", _dynamic_tool_names=["search_web"])]

        assert [c.content for c in chunks] == ["a"]
        assert "_dynamic_tool_names" not in captured
        assert "_dynamic_tool_names" not in sdk_client.chat.completions.create.call_args.kwargs
