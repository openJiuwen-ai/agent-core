# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import (
    AssistantMessageChunk,
    ModelClientConfig,
    ModelRequestConfig,
    UsageMetadata,
    UserMessage,
)
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import (
    ModelParamRule,
    OpenAIModelClient,
)
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.request_context import disabled_thinking_fallback_scope
from openjiuwen.core.foundation.llm.schema.config import LLMApiMode, LLMAuthMode
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, ToolMessage
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport


def _make_client() -> OpenAIModelClient:
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        api_key="sk-test-key",
        api_base="https://api.openai.com/v1",
        timeout=60.0,
        verify_ssl=False,
    )
    request_config = ModelRequestConfig(model="MiniMax-M3")
    return OpenAIModelClient(request_config, client_config)


class _UpperParser:
    async def parse(self, content: str) -> str:
        return content.upper()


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


def test_stream_chunk_reads_tool_calls_from_final_message():
    client = _make_client()
    chunk = _Obj(
        choices=[
            _Obj(
                delta=_Obj(content=""),
                message=_Obj(
                    content="",
                    tool_calls=[
                        _Obj(
                            id="call-1",
                            index=0,
                            function=_Obj(
                                name="task_tool",
                                arguments='{"subagent_type":"explore_agent"}',
                            ),
                        )
                    ],
                ),
                finish_reason="tool_calls",
                token_ids=None,
                logprobs=None,
            )
        ],
        usage=None,
        prompt_token_ids=None,
    )

    parsed = client._parse_stream_chunk(chunk)

    assert parsed is not None
    assert parsed.finish_reason == "tool_calls"
    assert parsed.tool_calls is not None
    assert parsed.tool_calls[0].id == "call-1"
    assert parsed.tool_calls[0].name == "task_tool"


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


def _dashscope_disabled_thinking_error() -> _OpenAIStyleError:
    message = (
        "litellm.BadRequestError:DashscopeException-该模型始终思考，不支持关闭思考;"
        "请使用low、high或max。.ReceivedModel Group=GLM-5.3-Flash\n"
        "Available ModelGroup Fallbacks=None"
    )
    body = {
        "error": {
            "message": message,
            "type": "invalid_request_error",
            "param": None,
            "code": 400,
        }
    }
    return _OpenAIStyleError(f"Error code: 400 - {body!r}", status_code=400, body=body)


@pytest.mark.asyncio
async def test_stream_parser_preserves_response_facts_through_usage_terminal() -> None:
    client = _make_client()
    parsed_chunks = [
        AssistantMessageChunk(
            content="answer",
            metadata={"source": "provider"},
            response_id="resp-actual",
            response_model="model-actual",
            provider_metadata={"service_tier": "priority"},
        ),
        AssistantMessageChunk(
            content="",
            usage_metadata=UsageMetadata(input_tokens=2, output_tokens=1, total_tokens=3),
            finish_reason="stop",
            response_id="resp-actual",
            response_model="model-actual",
            provider_metadata={"service_tier": "priority"},
        ),
    ]
    client._parse_stream_chunk = MagicMock(side_effect=parsed_chunks)

    class _Parser:
        async def parse(self, content):
            return {"parsed": content}

    async def _raw_stream():
        yield object()
        yield object()

    actual = [
        chunk
        async for chunk in client._astream_with_parser(_raw_stream(), _Parser())
    ]

    assert actual[0].metadata == {"source": "provider"}
    assert actual[0].parser_content == {"parsed": "answer"}
    assert actual[0].response_id == "resp-actual"
    assert actual[0].response_model == "model-actual"
    assert actual[0].provider_metadata == {"service_tier": "priority"}
    assert actual[1].usage_metadata.total_tokens == 3
    assert actual[1].finish_reason == "stop"
    assert actual[1].response_id == "resp-actual"
    assert actual[1].response_model == "model-actual"
    assert actual[1].provider_metadata == {"service_tier": "priority"}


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


class TestDisabledThinkingIntent:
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
            "enable_thinking": False,
            "chat_template_kwargs": {
                "enable_thinking": False,
                "template": "keep",
            },
        }
        assert "enable_thinking" not in sent_call
        assert "chat_template_kwargs" not in sent_call
        assert sent_call["reasoning"]["enabled"] is False
        assert sent_call["reasoning_effort"] == "off"

    @pytest.mark.asyncio
    async def test_rejected_disable_is_not_silently_retried_with_model_defaults(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(_unsupported_disabled_thinking_error())

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with pytest.raises(BaseError):
                await client.invoke("hello", **self._disabled_request_kwargs())

        assert sdk_client.chat.completions.create.call_count == 1

    @pytest.mark.asyncio
    async def test_symphony_retry_cache_stays_scoped_to_symphony_calls(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(
            _unsupported_disabled_thinking_error(),
            _response("retried"),
            _response("cached"),
            _response("other model"),
            _unsupported_disabled_thinking_error(),
        )

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with disabled_thinking_fallback_scope():
                retried = await client.invoke("hello", **self._disabled_request_kwargs())
                cached = await client.invoke("hello", **self._disabled_request_kwargs())
                other_model = await client.invoke(
                    "hello",
                    model="other-model",
                    **self._disabled_request_kwargs(),
                )

            with pytest.raises(BaseError):
                await client.invoke("hello", **self._disabled_request_kwargs())

        assert retried.content == "retried"
        assert cached.content == "cached"
        assert other_model.content == "other model"
        sent_calls = [call.kwargs for call in sdk_client.chat.completions.create.call_args_list]
        assert len(sent_calls) == 5

        # The first rejected call carries all configured disabled-thinking forms.
        assert sent_calls[0]["extra_body"] == {
            "routing": "blue",
            "thinking": {"type": "disabled"},
            "enable_thinking": False,
            "chat_template_kwargs": {"enable_thinking": False, "template": "keep"},
        }
        assert sent_calls[0]["reasoning"] == {"enabled": False, "budget": 32}
        assert sent_calls[0]["reasoning_effort"] == "off"

        # Retry and Symphony cache hits strip only disabled fields.
        for sent_call in sent_calls[1:3]:
            assert sent_call["extra_body"] == {
                "routing": "blue",
                "chat_template_kwargs": {"template": "keep"},
            }
            assert "chat_template_kwargs" not in sent_call
            assert sent_call["reasoning"] == {"budget": 32}
            assert "reasoning_effort" not in sent_call

        # Model-specific cache entries do not affect other models.
        assert sent_calls[3]["model"] == "other-model"
        assert sent_calls[3]["extra_body"]["thinking"] == {"type": "disabled"}

        # A cached Symphony refusal never changes a normal SDK call.
        assert sent_calls[4]["model"] == "MiniMax-M3"
        assert sent_calls[4]["extra_body"]["thinking"] == {"type": "disabled"}
        assert sent_calls[4]["reasoning_effort"] == "off"

    @pytest.mark.asyncio
    async def test_symphony_retries_dashscope_disabled_thinking_bad_request(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(
            _dashscope_disabled_thinking_error(),
            _response("retried"),
        )

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with disabled_thinking_fallback_scope():
                result = await client.invoke("hello", **self._disabled_request_kwargs())

        assert result.content == "retried"
        assert sdk_client.chat.completions.create.call_count == 2
        first_call, retry_call = [
            call.kwargs for call in sdk_client.chat.completions.create.call_args_list
        ]
        assert first_call["extra_body"]["thinking"] == {"type": "disabled"}
        assert retry_call["extra_body"] == {
            "routing": "blue",
            "chat_template_kwargs": {"template": "keep"},
        }
        assert retry_call["reasoning"] == {"budget": 32}
        assert "reasoning_effort" not in retry_call

    @pytest.mark.asyncio
    async def test_symphony_does_not_retry_unrelated_bad_request(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(
            _OpenAIStyleError(
                "Error code: 400 - {'error': {'message': 'invalid parameter'}}",
                status_code=400,
                body={"error": {"message": "invalid parameter", "code": 400}},
            )
        )

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with disabled_thinking_fallback_scope():
                with pytest.raises(BaseError):
                    await client.invoke("hello", **self._disabled_request_kwargs())

        assert sdk_client.chat.completions.create.call_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [401, 403, 408, 429, 500, 503])
    async def test_symphony_does_not_retry_non_compatibility_statuses(self, status_code):
        client = _make_client()
        error = _OpenAIStyleError(
            "code 1210: disabled thinking is unsupported",
            status_code=status_code,
        )
        sdk_client = _mock_sdk_client(error)

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with disabled_thinking_fallback_scope():
                with pytest.raises(BaseError):
                    await client.invoke("hello", **self._disabled_request_kwargs())

        assert sdk_client.chat.completions.create.call_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "message",
        [
            "Reasoning is mandatory for this endpoint and cannot be disabled.",
            "Reasoning is mandatory for this endpoint and can't be disabled.",
        ],
    )
    async def test_symphony_fallback_retries_passive_cannot_be_disabled_refusal(self, message):
        client = _make_client()
        sdk_client = _mock_sdk_client(
            _OpenAIStyleError(
                f"Error code: 400 - {{'error': {{'message': '{message}', 'code': 400}}}}",
                status_code=400,
                body={"error": {"message": message, "code": 400}},
            ),
            _response("retried"),
        )

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with disabled_thinking_fallback_scope():
                result = await client.invoke("hello", **self._disabled_request_kwargs())

        assert result.content == "retried"
        sent_calls = [call.kwargs for call in sdk_client.chat.completions.create.call_args_list]
        assert len(sent_calls) == 2
        assert sent_calls[0]["reasoning_effort"] == "off"
        assert "reasoning_effort" not in sent_calls[1]

    @pytest.mark.asyncio
    async def test_symphony_fallback_does_not_retry_a_failed_retry(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(
            _unsupported_disabled_thinking_error(),
            _unsupported_disabled_thinking_error(),
        )

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with disabled_thinking_fallback_scope():
                with pytest.raises(BaseError):
                    await client.invoke("hello", **self._disabled_request_kwargs())

        assert sdk_client.chat.completions.create.call_count == 2

    @pytest.mark.asyncio
    async def test_stream_rejected_disable_is_not_silently_retried(self):
        client = _make_client()
        sdk_client = _mock_sdk_client(_unsupported_disabled_thinking_error())

        with patch.object(client, "_create_async_openai_client", return_value=sdk_client):
            with pytest.raises(BaseError):
                _ = [chunk async for chunk in client.stream("hello", **self._disabled_request_kwargs())]

        assert sdk_client.chat.completions.create.call_count == 1


def _build_messages_params(model: str, messages: list, *, endpoint_profile: str | None = "vllm") -> dict:
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile=endpoint_profile,
        api_key="sk-test-key",
        api_base="https://example.invalid/v1",
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model=model), client_config)
    return client._build_request_params(
        messages=messages,
        tools=None,
        temperature=None,
        top_p=None,
        model=model,
        stop=None,
        max_tokens=None,
        stream=False,
    )


def test_unset_sampling_params_are_omitted_from_chat_request():
    params = _build_messages_params(
        "gpt-4o-mini",
        [{"role": "user", "content": "hello"}],
    )

    assert "temperature" not in params
    assert "top_p" not in params


def test_configured_sampling_params_are_forwarded_on_chat_request():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        api_key="sk-test-key",
        api_base="https://example.invalid/v1",
        verify_ssl=False,
    )
    client = OpenAIModelClient(
        ModelRequestConfig(model="gpt-4o-mini", temperature=0.2, top_p=0.8),
        client_config,
    )

    params = client._build_request_params(
        messages=[{"role": "user", "content": "hello"}],
        tools=None,
        temperature=None,
        top_p=None,
        model=None,
        stop=None,
        max_tokens=None,
        stream=False,
    )

    assert params["temperature"] == 0.2
    assert params["top_p"] == 0.8


def test_deepseek_model_name_adds_empty_reasoning_content_without_profile():
    params = _build_messages_params(
        "DeepSeek-V4-Pro",
        [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ],
    )

    assert params["messages"][1]["reasoning_content"] == ""


def test_non_deepseek_model_does_not_add_reasoning_content():
    params = _build_messages_params(
        "GLM-5.2",
        [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ],
    )

    assert "reasoning_content" not in params["messages"][1]


def test_deepseek_model_keeps_existing_reasoning_content():
    params = _build_messages_params(
        "deepseek-v4-pro",
        [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi", "reasoning_content": "real thinking"},
        ],
    )

    assert params["messages"][1]["reasoning_content"] == "real thinking"


@pytest.mark.parametrize("model", ["deepseek-flash", "gpt-5.5", "GLM-5.2"])
def test_deepseek_replays_text_and_tool_thinking_without_changing_other_models(model: str):
    messages = [
        UserMessage(content="initial task"),
        AssistantMessage(content="first answer", reasoning_content="original text reasoning"),
        UserMessage(content="use the tool next"),
        AssistantMessage(
            content="",
            reasoning_content="original tool reasoning",
            tool_calls=[ToolCall(id="call-1", type="function", name="echo", arguments="{}")],
        ),
        ToolMessage(content="observed result", tool_call_id="call-1"),
    ]
    before = [message.model_dump() for message in messages]

    params = _build_messages_params(model, messages, endpoint_profile=None)

    if model == "deepseek-flash":
        assert params["messages"][1]["reasoning_content"] == "original text reasoning"
    else:
        assert "reasoning_content" not in params["messages"][1]
    assert params["messages"][3]["reasoning_content"] == "original tool reasoning"
    assert params["messages"][3]["tool_calls"][0]["id"] == "call-1"
    assert params["messages"][4]["tool_call_id"] == "call-1"
    assert [message.model_dump() for message in messages] == before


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


def test_dashscope_profile_converts_text_and_reference_images_for_generation():
    client_config = ModelClientConfig(
        client_provider="OpenAI",
        endpoint_profile="dashscope",
        api_key="sk-test-key",
        api_base="https://dashscope.aliyuncs.com",
        verify_ssl=False,
    )
    client = OpenAIModelClient(ModelRequestConfig(model="wan2.6-image"), client_config)

    content = client._dashscope_image_content([
        UserMessage(content=[
            {"text": "turn this into watercolor"},
            {"image": "https://example.test/source.png"},
            {"image_url": {"url": "https://example.test/ref.png"}},
        ])
    ])

    assert content == [
        {"text": "turn this into watercolor"},
        {"image": "https://example.test/source.png"},
        {"image": "https://example.test/ref.png"},
    ]


@pytest.mark.parametrize(
    "content",
    [
        [{"text": "prompt", "extra": "ignored"}],
        [{"text": "prompt"}, {"image": "https://example.test/a.png", "extra": "ignored"}],
        [{"text": "prompt"}, {"image_url": {"url": ""}}],
        [{"text": "prompt"}, {"type": "image", "image": "https://example.test/a.png"}],
    ],
)
def test_dashscope_profile_rejects_invalid_image_generation_content(content):
    with pytest.raises(BaseError):
        OpenAIModelClient._dashscope_image_content([UserMessage(content=content)])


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
        turn_num=6,
    )
    client._move_openai_extra_body_extensions(params)

    assert params["extra_body"]["agent_hint"] == {
        "session_id": "child",
        "parent_session_id": "parent",
        "turn_num": 6,
    }
    assert "agent_hint" not in params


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


@pytest.mark.asyncio
async def test_parse_response_preserves_additive_provider_facts():
    response = _Obj(
        id="resp-1",
        model="returned-model",
        system_fingerprint="fp-1",
        service_tier="default",
        prompt_token_ids=[1, 2],
        usage=_Obj(
            prompt_tokens=3,
            completion_tokens=2,
            total_tokens=5,
            input_tokens_details=_Obj(
                cached_tokens=1,
                cache_creation_tokens=1,
            ),
        ),
        choices=[
            _Obj(
                message=_Obj(content="answer"),
                finish_reason="stop",
                token_ids=[3, 4],
                logprobs=None,
            )
        ],
    )

    message = await _make_client()._parse_response(response, None)

    assert message.response_id == "resp-1"
    assert message.response_model == "returned-model"
    assert message.provider_metadata == {
        "system_fingerprint": "fp-1",
        "service_tier": "default",
    }
    assert message.prompt_token_ids == [1, 2]
    assert message.completion_token_ids == [3, 4]
    assert message.usage_metadata.cache_tokens == 1
    assert message.usage_metadata.cache_creation_input_tokens == 1


@pytest.mark.asyncio
async def test_parse_response_usage_model_name_prefers_served_model():
    response = _Obj(
        id="resp-2",
        model="qwen3-max-served",
        usage=_Obj(prompt_tokens=3, completion_tokens=2, total_tokens=5),
        choices=[_Obj(message=_Obj(content="answer"), finish_reason="stop")],
    )

    message = await _make_client()._parse_response(response, None)

    assert message.usage_metadata is not None
    assert message.usage_metadata.model_name == "qwen3-max-served"


@pytest.mark.asyncio
async def test_parse_response_usage_model_name_falls_back_to_request_config():
    response = _Obj(
        id="resp-3",
        usage=_Obj(prompt_tokens=3, completion_tokens=2, total_tokens=5),
        choices=[_Obj(message=_Obj(content="answer"), finish_reason="stop")],
    )

    message = await _make_client()._parse_response(response, None)

    assert message.usage_metadata is not None
    assert message.usage_metadata.model_name == "MiniMax-M3"


def test_parse_stream_chunk_usage_model_name_prefers_served_model():
    chunk = _Obj(
        model="qwen3-max-served",
        usage=_Obj(prompt_tokens=3, completion_tokens=2, total_tokens=5),
        choices=[],
    )

    parsed = _make_client()._parse_stream_chunk(chunk)

    assert parsed is not None
    assert parsed.usage_metadata is not None
    assert parsed.usage_metadata.model_name == "qwen3-max-served"


def test_parse_stream_chunk_usage_model_name_falls_back_to_request_config():
    chunk = _Obj(
        usage=_Obj(prompt_tokens=3, completion_tokens=2, total_tokens=5),
        choices=[],
    )

    parsed = _make_client()._parse_stream_chunk(chunk)

    assert parsed is not None
    assert parsed.usage_metadata is not None
    assert parsed.usage_metadata.model_name == "MiniMax-M3"


class TestOpenAIResponsesApiKeyMode:
    """With api_mode=responses, ResponsesModelClient talks to /responses."""

    @staticmethod
    def _make_responses_client(client_class=ResponsesModelClient):
        client_config = ModelClientConfig(
            client_provider="OpenAI",
            api_key="sk-test-key",
            api_base="https://api.openai.com/v1",
            api_mode=LLMApiMode.Responses,
            timeout=60.0,
            verify_ssl=False,
        )
        request_config = ModelRequestConfig(model="gpt-5.4-mini", temperature=0.2, top_p=0.1)
        return client_class(request_config, client_config)

    @staticmethod
    def _responses_stream_body() -> bytes:
        return (
            "event: response.output_text.delta\n"
            'data: {"delta":"ok"}\n\n'
            "event: response.completed\n"
            'data: {"response":{"id":"resp-1","model":"gpt-returned","status":"completed",'
            '"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3,'
            '"input_tokens_details":{"cache_creation_tokens":1}}}}\n\n'
        ).encode()

    def test_uses_responses_api_detects_api_mode(self):
        assert self._make_responses_client(OpenAIModelClient)._uses_responses_api() is True
        assert _make_client()._uses_responses_api() is False

    @pytest.mark.asyncio
    async def test_invoke_routes_to_responses_endpoint_with_api_key(self):
        import httpx

        seen_request = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            seen_request["headers"] = request.headers
            seen_request["body"] = json.loads(request.content.decode())
            return httpx.Response(
                200,
                content=self._responses_stream_body(),
                headers={"content-type": "text/event-stream"},
            )

        client = self._make_responses_client()
        with patch.object(
            client,
            "_make_responses_transport",
            return_value=OpenAIAccountResponsesTransport(transport=httpx.MockTransport(handler)),
        ):
            response = await client.invoke("hello", session_id="session-1", custom_headers={"X-Request": "v"})

        assert seen_request["headers"]["Authorization"] == "Bearer sk-test-key"
        assert seen_request["headers"]["X-Request"] == "v"
        assert seen_request["body"]["model"] == "gpt-5.4-mini"
        assert seen_request["body"]["stream"] is True
        assert response.content == "ok"
        assert response.response_id == "resp-1"
        assert response.usage_metadata.total_tokens == 3
        assert response.usage_metadata.cache_creation_input_tokens == 1

    @pytest.mark.asyncio
    async def test_invoke_sends_sampling_params_by_default(self):
        import httpx

        seen_body = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            seen_body.update(json.loads(request.content.decode()))
            return httpx.Response(
                200,
                content=(
                    "event: response.output_text.delta\n"
                    'data: {"delta":"ok"}\n\n'
                    "event: response.completed\n"
                    'data: {"response":{"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
                ).encode(),
                headers={"content-type": "text/event-stream"},
            )

        client = self._make_responses_client()
        with patch.object(
            client,
            "_make_responses_transport",
            return_value=OpenAIAccountResponsesTransport(transport=httpx.MockTransport(handler)),
        ):
            await client.invoke("hello", temperature=0.3, top_p=0.9)

        assert seen_body["temperature"] == 0.3
        # api.openai.com takes only one of temperature/top_p.
        assert "top_p" not in seen_body

    @pytest.mark.asyncio
    async def test_stream_routes_to_responses_endpoint_with_api_key(self):
        import httpx

        seen_request = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            seen_request["headers"] = request.headers
            seen_request["body"] = json.loads(request.content.decode())
            return httpx.Response(
                200,
                content=self._responses_stream_body(),
                headers={"content-type": "text/event-stream"},
            )

        client = self._make_responses_client()
        with patch.object(
            client,
            "_make_responses_transport",
            return_value=OpenAIAccountResponsesTransport(transport=httpx.MockTransport(handler)),
        ):
            chunks = [chunk async for chunk in client.stream("hello")]

        assert seen_request["headers"]["Authorization"] == "Bearer sk-test-key"
        assert seen_request["body"]["model"] == "gpt-5.4-mini"
        assert seen_request["body"]["stream"] is True
        assert "".join(chunk.content for chunk in chunks) == "ok"
        assert chunks[-1].usage_metadata.total_tokens == 3

    @pytest.mark.asyncio
    async def test_stream_routes_to_responses_endpoint_with_output_parser(self):
        import httpx

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=(
                    "event: response.output_text.delta\n"
                    'data: {"delta":"ok"}\n\n'
                    "event: response.completed\n"
                    'data: {"response":{"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
                ).encode(),
                headers={"content-type": "text/event-stream"},
            )

        client = self._make_responses_client()
        with patch.object(
            client,
            "_make_responses_transport",
            return_value=OpenAIAccountResponsesTransport(transport=httpx.MockTransport(handler)),
        ):
            chunks = [chunk async for chunk in client.stream("hello", output_parser=_UpperParser())]

        assert "".join(chunk.content for chunk in chunks) == "ok"
        assert any(chunk.parser_content == "OK" for chunk in chunks)

    @pytest.mark.asyncio
    async def test_invoke_wraps_responses_transport_error(self):
        import httpx

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": {"message": "bad key"}})

        client = self._make_responses_client()
        with patch.object(
            client,
            "_make_responses_transport",
            return_value=OpenAIAccountResponsesTransport(transport=httpx.MockTransport(handler)),
        ):
            with pytest.raises(BaseError):
                await client.invoke("hello")

    @pytest.mark.asyncio
    async def test_direct_openai_client_hands_responses_calls_off_and_warns_once(self, monkeypatch):
        import httpx

        seen_requests = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append((request.headers.get("X-Request"), json.loads(request.content.decode())["model"]))
            return httpx.Response(
                200,
                content=self._responses_stream_body(),
                headers={"content-type": "text/event-stream"},
            )

        monkeypatch.setattr(OpenAIModelClient, "_responses_hand_off_warned", False)
        client = self._make_responses_client(OpenAIModelClient)
        with patch.object(
            ResponsesModelClient,
            "_make_responses_transport",
            side_effect=lambda **_: OpenAIAccountResponsesTransport(transport=httpx.MockTransport(handler)),
        ), patch("openjiuwen.core.foundation.llm.model_clients.openai_model_client.llm_logger") as logger:
            response = await client.invoke("hello", custom_headers={"X-Request": "v"})
            chunks = [chunk async for chunk in client.stream("hello")]
            await self._make_responses_client(OpenAIModelClient).invoke("hello")

        assert response.content == "ok"
        assert "".join(chunk.content for chunk in chunks) == "ok"
        assert seen_requests == [("v", "gpt-5.4-mini"), (None, "gpt-5.4-mini"), (None, "gpt-5.4-mini")]
        logger.warning.assert_called_once()
        assert "ResponsesModelClient" in logger.warning.call_args.args[0]

    @pytest.mark.asyncio
    async def test_hand_off_uses_configs_replaced_after_the_first_call(self):
        """Chat mode reads the configs on every call; the hand-off client is rebuilt when they are replaced."""
        import copy

        import httpx

        seen_requests = []

        async def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode())
            seen_requests.append((request.url.host, request.headers.get("Authorization"), body["model"]))
            return httpx.Response(
                200,
                content=self._responses_stream_body(),
                headers={"content-type": "text/event-stream"},
            )

        client = self._make_responses_client(OpenAIModelClient)
        with patch.object(
            ResponsesModelClient,
            "_make_responses_transport",
            autospec=True,
            side_effect=lambda responses_client, **_: OpenAIAccountResponsesTransport(
                base_url=responses_client.model_client_config.api_base,
                transport=httpx.MockTransport(handler),
            ),
        ):
            await client.invoke("hello")
            first_hand_off = client._responses_client
            await client.invoke("hello")
            kept_while_unchanged = client._responses_client is first_hand_off
            client.model_config = ModelRequestConfig(model="gpt-5.4")
            client.model_client_config = client.model_client_config.model_copy(
                update={"api_base": "https://b.example.test/v1", "api_key": "sk-b"}
            )
            await client.invoke("hello")
            copied = copy.copy(client)
            copied.model_config = ModelRequestConfig(model="gpt-5.4-nano")
            await copied.invoke("hello")
            await client.invoke("hello")

        assert kept_while_unchanged
        assert seen_requests == [
            ("api.openai.com", "Bearer sk-test-key", "gpt-5.4-mini"),
            ("api.openai.com", "Bearer sk-test-key", "gpt-5.4-mini"),
            ("b.example.test", "Bearer sk-b", "gpt-5.4"),
            ("b.example.test", "Bearer sk-b", "gpt-5.4-nano"),
            ("b.example.test", "Bearer sk-b", "gpt-5.4"),
        ]

    @pytest.mark.asyncio
    async def test_hand_off_keeps_refused_parameters_after_a_config_is_replaced(self):
        """A rebuilt hand-off client keeps the refused temperature, so it is not sent and refused again."""
        import httpx

        sent_bodies = []

        async def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode())
            sent_bodies.append(body)
            if "temperature" in body:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": "Unsupported parameter: 'temperature' is not supported with this model.",
                            "type": "invalid_request_error",
                            "param": "temperature",
                            "code": "unsupported_parameter",
                        }
                    },
                )
            return httpx.Response(
                200,
                content=self._responses_stream_body(),
                headers={"content-type": "text/event-stream"},
            )

        client = self._make_responses_client(OpenAIModelClient)
        with patch.object(
            ResponsesModelClient,
            "_make_responses_transport",
            autospec=True,
            side_effect=lambda responses_client, **_: OpenAIAccountResponsesTransport(
                base_url=responses_client.model_client_config.api_base,
                transport=httpx.MockTransport(handler),
                request_fallback=responses_client._responses_request_fallback,
            ),
        ):
            await client.invoke("hello")
            first_hand_off = client._responses_client
            first_hand_off._affinity_warning_logged = True
            client.model_client_config = client.model_client_config.model_copy(update={"api_key": "sk-rotated"})
            await client.invoke("hello")

        assert client._responses_client is not first_hand_off
        # The first call learns the refusal (refused, then sent without temperature); after the
        # replacement, one request without it.
        assert ["temperature" in body for body in sent_bodies] == [True, False, False]
        assert client._responses_client._affinity_warning_logged

    @pytest.mark.asyncio
    async def test_hand_off_sends_a_refused_sealed_copy_in_the_new_endpoint_s_form(self):
        """After a config change, the text retry builds what the new endpoint takes, not the old one."""
        import httpx

        from openjiuwen.core.foundation.llm.utils.responses_plan import request_origin

        sent_inputs = []

        async def handler(request: httpx.Request) -> httpx.Response:
            sent = json.loads(request.content.decode())["input"]
            sent_inputs.append(sent)
            if any(item.get("encrypted_content") for item in sent):
                error = {"message": "The encrypted content could not be verified.", "type": "invalid_request_error",
                         "code": "invalid_encrypted_content"}
                return httpx.Response(400, json={"error": error})
            return httpx.Response(
                200,
                content=self._responses_stream_body(),
                headers={"content-type": "text/event-stream"},
            )

        client = self._make_responses_client(OpenAIModelClient)
        openai_config = client.model_client_config
        client.model_client_config = openai_config.model_copy(
            update={"api_base": "http://localhost:30000/v1", "endpoint_profile": "sglang"}
        )
        reasoning = {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "Plan."}],
                     "encrypted_content": "gAAAA-elsewhere"}
        saved = {"version": 1, "origin": request_origin(openai_config, model="gpt-5.4-mini"), "reasoning_tokens": 40,
                 "items": [reasoning, {"type": "function_call", "call_id": "call_1", "name": "get_weather"}]}
        history = [
            UserMessage(content="Weather?"),
            AssistantMessage(content="", metadata={"responses_items": saved}, tool_calls=[
                ToolCall(id="call_1", type="function", name="get_weather", arguments="{}", index=0)]),
            ToolMessage(content="Sunny.", tool_call_id="call_1"),
        ]
        with patch.object(
            ResponsesModelClient,
            "_make_responses_transport",
            autospec=True,
            side_effect=lambda responses_client, **_: OpenAIAccountResponsesTransport(
                base_url=responses_client.model_client_config.api_base,
                transport=httpx.MockTransport(handler),
                request_fallback=responses_client._responses_request_fallback,
            ),
        ):
            await client.invoke("hello")
            client.model_client_config = openai_config
            await client.invoke(history)

        retried = [item for item in sent_inputs[-1]
                   if item.get("type") == "reasoning" or item.get("role") == "assistant"]
        assert retried == [
            {"role": "assistant", "content": [{"type": "output_text", "text": "[Earlier reasoning]\nPlan."}]}
        ]

    def test_responses_client_does_not_use_the_chat_client(self):
        import inspect
        from pathlib import Path

        source = Path(inspect.getfile(ResponsesModelClient)).read_text(encoding="utf-8")

        assert "openai_model_client" not in source
        assert "OpenAIModelClient(" not in source


@pytest.mark.asyncio
async def test_stream_error_after_output_logs_original_traceback_context() -> None:
    client = _make_client()
    sdk_client = MagicMock()
    output = AssistantMessageChunk(content="4")

    async def failing_stream():
        yield object()
        raise RuntimeError("Event loop is closed")

    chunks = []
    with (
        patch.object(client, "_create_async_openai_client", return_value=sdk_client),
        patch.object(client._chat_request_fallback, "call", new_callable=AsyncMock) as call,
        patch.object(client, "_parse_stream_chunk", return_value=output),
        patch("openjiuwen.core.foundation.llm.model_clients.openai_model_client.trigger", new_callable=AsyncMock),
        patch("openjiuwen.core.foundation.llm.model_clients.openai_model_client.llm_logger") as log,
    ):
        call.return_value = failing_stream()
        with pytest.raises(BaseError) as raised:
            async for chunk in client.stream(messages=[UserMessage(content="1 + 3")]):
                chunks.append(chunk)

    assert chunks == [output]
    assert isinstance(raised.value.__cause__, RuntimeError)
    log.exception.assert_called_once()
    context = log.exception.call_args.kwargs["metadata"]
    assert context["stage"] == "stream_read"
    assert context["output_emitted"] is True
    assert context["shared_client"] is True
    assert context["client_id"] == id(sdk_client)
    assert context["event_loop_id"] is not None


@pytest.mark.asyncio
async def test_affinity_stream_error_does_not_report_unused_sdk_client() -> None:
    client = _make_client()
    sdk_client = MagicMock()
    output = AssistantMessageChunk(content="4")

    async def failing_affinity_stream():
        yield output
        raise RuntimeError("Event loop is closed")

    chunks = []
    with (
        patch.object(client, "_uses_affinity_gateway", return_value=True),
        patch.object(client, "_create_async_openai_client", return_value=sdk_client),
        patch.object(client, "_iter_affinity_gateway_stream", return_value=failing_affinity_stream()),
        patch("openjiuwen.core.foundation.llm.model_clients.openai_model_client.trigger", new_callable=AsyncMock),
        patch("openjiuwen.core.foundation.llm.model_clients.openai_model_client.llm_logger") as log,
    ):
        with pytest.raises(BaseError):
            async for chunk in client.stream(messages=[UserMessage(content="1 + 3")]):
                chunks.append(chunk)

    assert chunks == [output]
    context = log.exception.call_args.kwargs["metadata"]
    assert context["stage"] == "affinity_stream"
    assert context["output_emitted"] is True
    assert context["shared_client"] is False
    assert context["client_id"] is None


def test_empty_model_raises_model_config_error():
    client = _make_client()
    client.model_config = ModelRequestConfig(model="")

    with pytest.raises(BaseError, match="The model cannot be None") as exc_info:
        client._build_request_params(
            messages="hello", tools=None, temperature=None, top_p=None,
            model=None, stop=None, max_tokens=None, stream=False,
        )

    assert exc_info.value.status is StatusCode.MODEL_CONFIG_ERROR
    assert exc_info.value.code == 181003
