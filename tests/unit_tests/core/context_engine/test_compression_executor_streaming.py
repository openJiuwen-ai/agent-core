# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Streaming CompressionExecutor behaviour: reassembly, parsing and fallback."""

import asyncio
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.context_engine.base import ContextWindow
from openjiuwen.core.context_engine.compaction import _InstructionModel
from openjiuwen.core.context_engine.context.compression_scope import context_compression_operation
from openjiuwen.core.context_engine.processor.forked.compressor.base import PrefixCompactSpan
from openjiuwen.core.context_engine.processor.forked.compressor.dialogue_compressor import (
    DialogueCompressor,
    DialogueCompressorConfig,
)
from openjiuwen.core.context_engine.processor.forked.compressor.support.compression_executor import (
    CompressionError,
    CompressionErrorKind,
    CompressionExecutor,
    CompressionRequest,
    _should_fallback_to_invoke,
)
from openjiuwen.core.foundation.llm import AssistantMessage, Model, ProviderType, UserMessage
from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.schema.message import UsageMetadata
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall


class _Parser:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[str] = []
        self.error = error

    async def parse(self, content: str):
        self.calls.append(content)
        if self.error is not None:
            raise self.error
        return {"parsed": content}


class _StreamModel:
    """Fake model recording stream/invoke kwargs and replaying canned behaviour."""

    def __init__(self, chunks=None, *, stream_error=None, invoke_response=None) -> None:
        self.chunks = list(chunks or [])
        self.stream_error = stream_error
        self.invoke_response = invoke_response
        self.stream_calls: list[dict] = []
        self.invoke_calls: list[dict] = []

    def stream(self, **kwargs):
        self.stream_calls.append(kwargs)

        async def _generate():
            if self.stream_error is not None:
                raise self.stream_error
            for chunk in self.chunks:
                yield chunk

        return _generate()

    async def invoke(self, **kwargs):
        self.invoke_calls.append(kwargs)
        if self.invoke_response is not None:
            return self.invoke_response
        return AssistantMessage(content="invoke-fallback")


class _StreamUnsupportedError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None, body: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def _stream_unsupported_error() -> _StreamUnsupportedError:
    return _StreamUnsupportedError(
        "Error code: 400 - streaming is not supported by this endpoint",
        status_code=400,
        body={"error": {"message": "streaming is not supported", "type": "invalid_request_error"}},
    )


def _stream_options_error() -> _StreamUnsupportedError:
    return _StreamUnsupportedError(
        "Error code: 400 - Unknown parameter: stream_options",
        status_code=400,
        body={
            "error": {
                "message": "Unknown parameter: stream_options",
                "type": "invalid_request_error",
                "param": "stream_options",
                "code": "unknown_parameter",
            }
        },
    )


def _request(**overrides) -> CompressionRequest:
    values = {
        "prompt": "summarize",
        "context_messages": [UserMessage(content="history")],
    }
    values.update(overrides)
    return CompressionRequest(**values)


@pytest.mark.asyncio
async def test_stream_reassembles_multi_chunk_message_with_full_field_parity():
    usage = UsageMetadata(input_tokens=7, output_tokens=3, total_tokens=10)
    model = _StreamModel([
        AssistantMessageChunk(
            content="Sum",
            reasoning_content="th",
            tool_calls=[ToolCall(id="call-1", type="function", name="read", arguments='{"pa', index=0)],
            response_id="resp-1",
            response_model="mock-model",
            provider_metadata={"a": 1},
        ),
        AssistantMessageChunk(
            content="mary",
            reasoning_content="ink",
            tool_calls=[ToolCall(id="call-1", type="function", name="", arguments='th":1}', index=0)],
            usage_metadata=usage,
            finish_reason="stop",
        ),
    ])
    executor = CompressionExecutor(model, enable_streaming=True)

    result = await executor.invoke(_request())

    response = result.response
    assert response.content == "Summary"
    # reasoning_content stays strictly isolated from content
    assert response.reasoning_content == "think"
    assert response.tool_calls is not None
    assert len(response.tool_calls) == 1
    assert response.tool_calls[0].id == "call-1"
    assert response.tool_calls[0].name == "read"
    assert response.tool_calls[0].arguments == '{"path":1}'
    assert response.usage_metadata == usage
    assert response.finish_reason == "stop"
    assert response.response_id == "resp-1"
    assert response.response_model == "mock-model"
    assert response.provider_metadata == {"a": 1}
    assert result.usage == usage
    assert executor.last_response is response


@pytest.mark.asyncio
async def test_non_chunk_stream_items_are_ignored_and_empty_stream_yields_empty_message():
    model = _StreamModel(["framing", AssistantMessageChunk(content="text")])
    result = await CompressionExecutor(model, enable_streaming=True).invoke(_request())
    assert result.response.content == "text"

    empty_model = _StreamModel([])
    empty_result = await CompressionExecutor(empty_model, enable_streaming=True).invoke(_request())
    assert isinstance(empty_result.response, AssistantMessage)
    assert empty_result.response.content == ""


@pytest.mark.asyncio
async def test_output_parser_runs_once_post_stream_and_is_not_forwarded_to_stream():
    parser = _Parser()
    model = _StreamModel([
        AssistantMessageChunk(content="Sum"),
        AssistantMessageChunk(content="mary"),
    ])
    result = await CompressionExecutor(model, enable_streaming=True).invoke(_request(output_parser=parser))

    assert parser.calls == ["Summary"]
    assert result.response.parser_content == {"parsed": "Summary"}
    assert model.stream_calls
    assert "output_parser" not in model.stream_calls[0]


@pytest.mark.asyncio
async def test_parser_failure_leaves_parser_content_none():
    parser = _Parser(error=ValueError("bad json"))
    model = _StreamModel([AssistantMessageChunk(content="broken")])
    result = await CompressionExecutor(model, enable_streaming=True).invoke(_request(output_parser=parser))

    assert parser.calls == ["broken"]
    assert result.response.parser_content is None
    assert result.response.content == "broken"


@pytest.mark.asyncio
async def test_instruction_model_stream_injects_instructions_without_mutating_input():
    model = _StreamModel([AssistantMessageChunk(content="chunk")])
    failures: list[BaseException] = []
    wrapper = _InstructionModel(model, "keep API contracts", failures)
    original = UserMessage(content="history")

    chunks = [chunk.content async for chunk in wrapper.stream(messages=[original])]

    assert chunks == ["chunk"]
    injected = model.stream_calls[0]["messages"]
    assert "Additional compaction requirements:" in injected[0].content
    assert "keep API contracts" in injected[0].content
    assert original.content == "history"
    assert failures == []


@pytest.mark.asyncio
async def test_instruction_model_stream_records_exception_but_not_cancellation():
    model = _StreamModel(stream_error=OSError("provider failed"))
    failures: list[BaseException] = []
    wrapper = _InstructionModel(model, None, failures)

    with pytest.raises(OSError, match="provider failed"):
        async for _ in wrapper.stream(messages=[UserMessage(content="history")]):
            pass

    assert len(failures) == 1
    assert isinstance(failures[0], OSError)

    cancel_model = _StreamModel(stream_error=asyncio.CancelledError())
    cancel_failures: list[BaseException] = []
    cancel_wrapper = _InstructionModel(cancel_model, None, cancel_failures)
    with pytest.raises(asyncio.CancelledError):
        async for _ in cancel_wrapper.stream(messages=[UserMessage(content="history")]):
            pass
    assert cancel_failures == []


@pytest.mark.asyncio
async def test_watchdog_idle_timeout_is_never_downgraded_to_invoke_fallback():
    client = SimpleNamespace()
    stream_calls: list[dict] = []
    invoke_calls: list[dict] = []

    async def stalled_stream(**kwargs):
        stream_calls.append(kwargs)
        yield AssistantMessageChunk(content="partial")
        await asyncio.sleep(1.0)
        yield AssistantMessageChunk(content="never")

    async def recording_invoke(**kwargs):
        invoke_calls.append(kwargs)
        return AssistantMessage(content="fallback")

    client.stream = stalled_stream
    client.invoke = recording_invoke
    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            timeout=30.0,
            compaction_timeout=300.0,
            stream_first_chunk_timeout=5.0,
            stream_idle_timeout=0.05,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client = client

    with context_compression_operation("op-watchdog-idle"):
        with pytest.raises(CompressionError) as exc_info:
            await CompressionExecutor(model, enable_streaming=True).invoke(_request())

    assert exc_info.value.kind == CompressionErrorKind.TIMEOUT
    assert "LLM stream timeout" in str(exc_info.value)
    assert invoke_calls == []
    assert len(stream_calls) == 1
    # Model.stream() must never receive compaction_timeout as a transport timeout.
    assert stream_calls[0]["timeout"] is None


@pytest.mark.asyncio
async def test_watchdog_first_token_timeout_retries_over_stream_via_retry_ladder():
    stream_calls: list[dict] = []
    invoke_calls: list[dict] = []

    async def stalled_first_chunk(**kwargs):
        stream_calls.append(kwargs)
        await asyncio.sleep(1.0)
        yield AssistantMessageChunk(content="never")

    async def healthy_stream(**kwargs):
        stream_calls.append(kwargs)
        yield AssistantMessageChunk(content="final summary", finish_reason="stop")

    async def recording_invoke(**kwargs):
        invoke_calls.append(kwargs)
        return AssistantMessage(content="fallback")

    attempts = {"count": 0}

    def stream_switch(**kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return stalled_first_chunk(**kwargs)
        return healthy_stream(**kwargs)

    client = SimpleNamespace(stream=stream_switch, invoke=recording_invoke)
    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            timeout=30.0,
            compaction_timeout=300.0,
            stream_first_chunk_timeout=0.05,
            stream_idle_timeout=5.0,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client = client
    processor = DialogueCompressor(DialogueCompressorConfig(enable_streaming_compaction=True))
    processor.rebind_model(model=model)

    class _FakeContext:
        def token_counter(self):
            return None

        def workspace_dir(self):
            return ""

        def session_id(self):
            return "session-stream"

        def context_id(self):
            return "context-stream"

        def get_session_ref(self):
            return None

    result = await processor._invoke_compression_with_retries(
        context=_FakeContext(),
        context_window=ContextWindow(),
        span=PrefixCompactSpan(
            preserved_prefix=[],
            messages_to_compress=[UserMessage(content="old")],
            protected_tail=[],
        ),
        prompt="compress this",
    )

    assert result is not None
    assert result[0].response.content == "final summary"
    assert len(stream_calls) == 2
    assert invoke_calls == []


@pytest.mark.asyncio
async def test_pre_first_chunk_stream_unsupported_error_falls_back_to_invoke():
    model = _StreamModel(stream_error=_stream_unsupported_error())
    executor = CompressionExecutor(model, enable_streaming=True)
    result = await executor.invoke(_request())

    assert result.response.content == "invoke-fallback"
    assert len(model.stream_calls) == 1
    assert len(model.invoke_calls) == 1
    assert model.invoke_calls[0]["messages"] == model.stream_calls[0]["messages"]


@pytest.mark.asyncio
async def test_not_implemented_error_falls_back_to_invoke():
    model = _StreamModel(stream_error=NotImplementedError("no streaming here"))
    result = await CompressionExecutor(model, enable_streaming=True).invoke(_request())
    assert result.response.content == "invoke-fallback"
    assert len(model.invoke_calls) == 1


@pytest.mark.asyncio
async def test_fallback_invoke_receives_output_parser_while_stream_does_not():
    parser = _Parser()
    model = _StreamModel(stream_error=_stream_unsupported_error())
    result = await CompressionExecutor(model, enable_streaming=True).invoke(_request(output_parser=parser))

    assert "output_parser" not in model.stream_calls[0]
    assert model.invoke_calls[0]["output_parser"] is parser
    # invoke() path parses server-side; post-stream parsing must not run twice.
    assert parser.calls == []
    assert result.response.content == "invoke-fallback"


@pytest.mark.asyncio
async def test_mid_stream_failure_never_falls_back_to_invoke():
    class _MidStreamError(Exception):
        pass

    async def broken_stream(**kwargs):
        yield AssistantMessageChunk(content="partial")
        raise _MidStreamError("connection reset mid-stream")

    model = SimpleNamespace(stream=broken_stream)
    invoke_calls: list[dict] = []

    async def recording_invoke(**kwargs):
        invoke_calls.append(kwargs)
        return AssistantMessage(content="fallback")

    model.invoke = recording_invoke
    with pytest.raises(CompressionError) as exc_info:
        await CompressionExecutor(model, enable_streaming=True).invoke(_request())
    assert invoke_calls == []
    assert isinstance(exc_info.value.original_error, _MidStreamError)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _stream_options_error(),
        _StreamUnsupportedError(
            "Error code: 400 - context length exceeded",
            status_code=400,
        ),
        _StreamUnsupportedError("Error code: 401 - unauthorized", status_code=401),
        _StreamUnsupportedError("Error code: 403 - forbidden", status_code=403),
        _StreamUnsupportedError("Error code: 429 - too many requests", status_code=429),
        _StreamUnsupportedError("Error code: 500 - internal error", status_code=500),
        _StreamUnsupportedError("Error code: 502 - bad gateway", status_code=502),
        _StreamUnsupportedError("Error code: 503 - unavailable", status_code=503),
    ],
)
async def test_gate_rejections_raise_without_invoke_fallback(error):
    model = _StreamModel(stream_error=error)
    with pytest.raises(CompressionError):
        await CompressionExecutor(model, enable_streaming=True).invoke(_request())
    assert model.invoke_calls == []


@pytest.mark.asyncio
async def test_fallback_invoke_failure_is_classified():
    model = _StreamModel(stream_error=_stream_unsupported_error())
    model.invoke_response = None

    async def failing_invoke(**kwargs):
        raise RuntimeError("fallback exploded")

    model.invoke = failing_invoke
    with pytest.raises(CompressionError, match="fallback exploded"):
        await CompressionExecutor(model, enable_streaming=True).invoke(_request())


@pytest.mark.asyncio
async def test_fallback_invoke_receives_compaction_timeout_and_stream_does_not():
    stream_calls: list[dict] = []
    invoke_calls: list[dict] = []

    def unsupported_stream(**kwargs):
        stream_calls.append(kwargs)

        async def _generate():
            raise _StreamUnsupportedError(
                "Error code: 400 - streaming is not supported",
                status_code=400,
            )
            yield  # pragma: no cover - makes this an async generator

        return _generate()

    async def recording_invoke(**kwargs):
        invoke_calls.append(kwargs)
        return AssistantMessage(content="fallback summary")

    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            timeout=1800.0,
            compaction_timeout=300.0,
            stream_first_chunk_timeout=5.0,
            stream_idle_timeout=5.0,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client = SimpleNamespace(stream=unsupported_stream, invoke=recording_invoke)

    with context_compression_operation("op-fallback-timeout"):
        result = await CompressionExecutor(model, enable_streaming=True).invoke(_request())

    assert result.response.content == "fallback summary"
    assert len(stream_calls) == 1
    assert stream_calls[0]["timeout"] is None
    assert stream_calls[0]["request_purpose"] == "compaction"
    assert len(invoke_calls) == 1
    assert invoke_calls[0]["timeout"] == 300.0
    assert invoke_calls[0]["request_purpose"] == "compaction"


@pytest.mark.asyncio
async def test_cancelled_mid_stream_closes_stream_and_releases_compressor_resources(monkeypatch):
    closed = {"inner_stream": False}
    stream_calls: list[dict] = []
    evict_calls: list[dict] = []
    cleanup_calls: list = []
    hook_end_calls: list[dict] = []

    class _StubHook:
        @staticmethod
        async def begin(model, request_kwargs, model_name):
            return ("lease", None)

        @staticmethod
        async def end(runtime_lease, *, succeeded):
            hook_end_calls.append({"succeeded": succeeded})

    monkeypatch.setattr(
        "openjiuwen.core.foundation.llm.model.KVCacheModelHook", _StubHook
    )

    def hanging_stream(**kwargs):
        stream_calls.append(kwargs)

        async def _generate():
            try:
                yield AssistantMessageChunk(content="first")
                await asyncio.sleep(30)
                yield AssistantMessageChunk(content="never")
            finally:
                closed["inner_stream"] = True

        return _generate()

    async def stub_evict(**kwargs):
        evict_calls.append(kwargs)
        return True

    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            timeout=30.0,
            stream_first_chunk_timeout=5.0,
            stream_idle_timeout=5.0,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client = SimpleNamespace(stream=hanging_stream, evict_kvc=stub_evict)
    processor = DialogueCompressor(DialogueCompressorConfig(enable_streaming_compaction=True))
    processor.rebind_model(model=model)

    identity = SimpleNamespace(cache_id="owner:compressor:dialogue", parent_cache_id="owner")
    original_cleanup = processor._cleanup_compressor_cache

    async def spy_cleanup(cleaned_identity):
        cleanup_calls.append(cleaned_identity)
        await original_cleanup(cleaned_identity)

    processor._cleanup_compressor_cache = spy_cleanup
    monkeypatch.setattr(
        processor, "_build_compressor_affinity", lambda context: ({"session_id": identity.cache_id}, identity)
    )

    class _FakeContext:
        def token_counter(self):
            return None

        def workspace_dir(self):
            return ""

        def session_id(self):
            return "owner"

        def context_id(self):
            return "context-owner"

        def get_session_ref(self):
            return None

    task = asyncio.create_task(
        processor._invoke_compression_with_retries(
            context=_FakeContext(),
            context_window=ContextWindow(),
            span=PrefixCompactSpan(
                preserved_prefix=[], messages_to_compress=[UserMessage(content="old")], protected_tail=[]
            ),
            prompt="compress this",
        )
    )
    await asyncio.sleep(0.2)
    assert len(stream_calls) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert closed["inner_stream"] is True
    assert hook_end_calls and hook_end_calls[0]["succeeded"] is False
    assert cleanup_calls == [identity]
    assert evict_calls and evict_calls[0]["session_id"] == identity.cache_id


@pytest.mark.parametrize(
    "error,expected",
    [
        (NotImplementedError("stream unsupported"), True),
        (_stream_unsupported_error(), True),
        (_StreamUnsupportedError("SSE not allowed", status_code=405), True),
        (_StreamUnsupportedError("text/event-stream is not permitted", status_code=501), True),
        (_stream_options_error(), False),
        (_StreamUnsupportedError("unauthorized", status_code=401), False),
        (_StreamUnsupportedError("forbidden", status_code=403), False),
        (_StreamUnsupportedError("too many requests", status_code=429), False),
        (_StreamUnsupportedError("internal error", status_code=500), False),
        (_StreamUnsupportedError("context length exceeded", status_code=400), False),
        (TimeoutError("hung"), False),
        (asyncio.CancelledError(), False),
    ],
)
def test_should_fallback_to_invoke_gate_table(error, expected):
    assert _should_fallback_to_invoke(error, received_any_chunk=False) is expected


def test_should_fallback_to_invoke_rejects_mid_stream_and_wrapped_timeout():
    assert _should_fallback_to_invoke(_stream_unsupported_error(), received_any_chunk=True) is False

    from openjiuwen.core.common.exception.codes import StatusCode

    timeout_error = BaseError(StatusCode.MODEL_CALL_FAILED, msg="LLM stream timeout: stream frame timeout")
    timeout_error.__cause__ = TimeoutError()
    assert _should_fallback_to_invoke(timeout_error, received_any_chunk=False) is False


def test_structured_stream_param_rejection_is_supported_and_stream_options_excluded():
    stream_rejection = _StreamUnsupportedError(
        "Error code: 400 - bad request",
        status_code=400,
        body={
            "error": {
                "message": "Unknown parameter: stream",
                "type": "invalid_request_error",
                "param": "stream",
                "code": "unknown_parameter",
            }
        },
    )
    assert _should_fallback_to_invoke(stream_rejection, received_any_chunk=False) is True

    value_error = _StreamUnsupportedError(
        "Error code: 400 - invalid type",
        status_code=400,
        body={
            "error": {
                "message": "Invalid type for 'stream'",
                "type": "invalid_request_error",
                "param": "stream",
                "code": "invalid_type",
            }
        },
    )
    assert _should_fallback_to_invoke(value_error, received_any_chunk=False) is False


def test_client_stream_error_wrapper_prefix_does_not_cause_false_fallback():
    from openjiuwen.core.common.exception.codes import StatusCode
    from openjiuwen.core.common.exception.errors import build_error

    # OpenAI/Anthropic/Responses clients wrap every stream failure in
    # "openAI API async stream error: ...". An unrelated 400 containing
    # "does not support" or "Unsupported parameter: stream_options" must NOT
    # match the wrapper's "stream" word and trigger invoke() fallback.
    thinking_cause = _StreamUnsupportedError(
        "Error code: 400 - K3.1 Pro does not support disabled thinking mode.",
        status_code=400,
    )
    wrapped_thinking = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg=f"openAI API async stream error: {thinking_cause}",
        cause=thinking_cause,
    )
    assert _should_fallback_to_invoke(wrapped_thinking, received_any_chunk=False) is False

    stream_options_cause = _stream_options_error()
    wrapped_stream_options = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg=f"openAI API async stream error: {stream_options_cause}",
        cause=stream_options_cause,
    )
    assert _should_fallback_to_invoke(wrapped_stream_options, received_any_chunk=False) is False

    real_stream_cause = _stream_unsupported_error()
    wrapped_real_stream = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg=f"openAI API async stream error: {real_stream_cause}",
        cause=real_stream_cause,
    )
    assert _should_fallback_to_invoke(wrapped_real_stream, received_any_chunk=False) is True


@pytest.mark.asyncio
async def test_default_opt_in_disabled_uses_invoke_not_stream():
    model = _StreamModel([AssistantMessageChunk(content="from-stream")])
    executor = CompressionExecutor(model)
    result = await executor.invoke(_request())
    assert result.response.content == "invoke-fallback"
    assert model.stream_calls == []
    assert len(model.invoke_calls) == 1

    processor = DialogueCompressor(DialogueCompressorConfig())
    processor.rebind_model(model=model)
    assert processor._compression_executor._enable_streaming is False


async def _make_compaction_engine(model_obj, *, enable_streaming_compaction: bool = True):
    from unittest.mock import AsyncMock

    from openjiuwen.core.context_engine import ContextEngine, ContextEngineConfig
    from openjiuwen.core.session.agent import Session

    engine = ContextEngine(
        ContextEngineConfig(enable_tiktoken_counter=False, enable_openrouter_model_context_window_tokens=False),
    )
    context = await engine.create_context(
        session=Session(session_id="default_session_id"),
        history_messages=[
            UserMessage(content="Keep project constraints. " * 200),
            AssistantMessage(content="Investigated files and interfaces. " * 200),
            UserMessage(content="Write tests next. " * 200),
            AssistantMessage(content="Current work remains pending."),
        ],
    )
    processor = DialogueCompressor(
        DialogueCompressorConfig(
            trigger_context_ratio=0.01,
            min_target_context_ratio=0.0,
            enable_streaming_compaction=enable_streaming_compaction,
        )
    )
    processor.rebind_model(model=model_obj)
    context._processors = [processor]
    context.get_session_ref().commit = AsyncMock()
    return engine, context


@pytest.mark.asyncio
async def test_compact_context_e2e_stream_refusal_falls_back_and_preserves_instructions():
    from openjiuwen.core.context_engine.compaction import message_fingerprint

    stream_calls: list[dict] = []
    invoke_calls: list[dict] = []

    def refusing_stream(**kwargs):
        stream_calls.append(kwargs)

        async def _gen():
            raise _stream_unsupported_error()
            yield  # pragma: no cover

        return _gen()

    async def fallback_invoke(**kwargs):
        invoke_calls.append(kwargs)
        return AssistantMessage(content="Fallback summary preserving API contracts.")

    model = SimpleNamespace(stream=refusing_stream, invoke=fallback_invoke)
    engine, context = await _make_compaction_engine(model, enable_streaming_compaction=True)
    before = message_fingerprint(context.get_messages())

    result = await engine.compact_context(instructions="Keep API contracts")

    assert result is not None
    assert message_fingerprint(context.get_messages()) != before
    assert "Fallback summary preserving API contracts." in str(context.get_messages())
    assert len(stream_calls) == 1
    assert len(invoke_calls) == 1
    assert "Keep API contracts" in invoke_calls[0]["messages"][0].content


@pytest.mark.asyncio
async def test_compact_context_e2e_transient_stream_timeout_retries_and_installs_summary(monkeypatch):
    from openjiuwen.core.context_engine.compaction import message_fingerprint
    from openjiuwen.core.context_engine.processor.forked.compressor import base as compressor_base

    monkeypatch.setattr(compressor_base, "_TRANSIENT_COMPRESSION_RETRY_BASE_DELAY_SECONDS", 0.0)
    attempts = {"count": 0}

    def flaky_stream(**kwargs):
        attempts["count"] += 1
        attempt = attempts["count"]

        async def _gen():
            if attempt == 1:
                raise TimeoutError("LLM stream timeout: first chunk timeout")
            yield AssistantMessageChunk(content="Retried stream summary.", finish_reason="stop")

        return _gen()

    async def recording_invoke(**kwargs):
        raise AssertionError("invoke() fallback should not run on timeout")

    model = SimpleNamespace(stream=flaky_stream, invoke=recording_invoke)
    engine, context = await _make_compaction_engine(model, enable_streaming_compaction=True)
    before = message_fingerprint(context.get_messages())

    result = await engine.compact_context()

    assert result is not None
    assert attempts["count"] == 2
    assert message_fingerprint(context.get_messages()) != before
    assert "Retried stream summary." in str(context.get_messages())


@pytest.mark.asyncio
async def test_compact_context_e2e_unrecovered_failure_raises_and_preserves_conversation():
    from openjiuwen.core.context_engine.compaction import message_fingerprint

    def broken_stream(**kwargs):
        async def _gen():
            raise RuntimeError("fatal provider error")
            yield  # pragma: no cover

        return _gen()

    model = SimpleNamespace(stream=broken_stream)
    engine, context = await _make_compaction_engine(model, enable_streaming_compaction=True)
    before = message_fingerprint(context.get_messages())

    with pytest.raises(RuntimeError, match="fatal provider error"):
        await engine.compact_context()

    assert message_fingerprint(context.get_messages()) == before


@pytest.mark.asyncio
async def test_independent_operation_success_does_not_clear_earlier_terminal_failure():
    failures: list[BaseException] = []
    attempts = {"count": 0}

    def switching_stream(**kwargs):
        attempts["count"] += 1
        attempt = attempts["count"]

        async def _gen():
            if attempt == 1:
                raise RuntimeError("operation 1 terminal failure")
            yield AssistantMessageChunk(content="operation 2 success", finish_reason="stop")

        return _gen()

    wrapper = _InstructionModel(SimpleNamespace(stream=switching_stream), "keep contracts", failures)
    executor = CompressionExecutor(wrapper, enable_streaming=True)

    with pytest.raises(CompressionError, match="operation 1 terminal failure"):
        await executor.invoke(_request())
    assert len(failures) == 1

    result2 = await executor.invoke(_request())
    assert result2.response.content == "operation 2 success"
    assert len(failures) == 1
    assert isinstance(failures[0], RuntimeError)
    assert "operation 1 terminal failure" in str(failures[0])


@pytest.mark.asyncio
async def test_multi_processor_draft_preserves_processor_a_terminal_failure_when_b_succeeds():
    def failing_stream(**kwargs):
        async def _gen():
            raise RuntimeError("processor A failed")
            yield  # pragma: no cover

        return _gen()

    def healthy_stream(**kwargs):
        async def _gen():
            yield AssistantMessageChunk(content="processor B summary", finish_reason="stop")

        return _gen()

    failures: list[BaseException] = []
    wrapper_a = _InstructionModel(SimpleNamespace(stream=failing_stream), None, failures)
    wrapper_b = _InstructionModel(SimpleNamespace(stream=healthy_stream), None, failures)

    with pytest.raises(CompressionError, match="processor A failed"):
        await CompressionExecutor(wrapper_a, enable_streaming=True).invoke(_request())
    result_b = await CompressionExecutor(wrapper_b, enable_streaming=True).invoke(_request())

    assert result_b.response.content == "processor B summary"
    assert len(failures) == 1
    assert "processor A failed" in str(failures[0])


@pytest.mark.asyncio
async def test_prompt_injection_guardrail_enforced_for_streaming_and_default_compaction():
    from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig, ProviderType
    from openjiuwen.core.runner.callback.errors import AbortError
    from openjiuwen.core.runner.callback.events import LLMCallEvents
    from openjiuwen.core.security.guardrail import (
        PromptInjectionGuardrail,
        register_guardrail,
        unregister_guardrail,
    )
    from openjiuwen.core.security.guardrail.models import RiskAssessment, RiskLevel

    inspected_texts: list[str] = []

    class _BlockedBackend:
        async def analyze(self, ctx):
            text = ctx.get_text() or str(ctx.content or "")
            inspected_texts.append(text)
            blocked = "INJECT_ME" in text
            return RiskAssessment(
                has_risk=blocked,
                risk_level=RiskLevel.CRITICAL if blocked else RiskLevel.SAFE,
                confidence=1.0 if blocked else 0.0,
                risk_type="prompt_injection" if blocked else None,
            )

    guardrail = PromptInjectionGuardrail(
        backend=_BlockedBackend(),
        events=[LLMCallEvents.LLM_INVOKE_INPUT, LLMCallEvents.LLM_STREAM_INPUT],
        enable_logging=False,
    )

    stream_calls = 0
    invoke_calls = 0

    async def healthy_stream(self, **kwargs):
        nonlocal stream_calls
        stream_calls += 1
        yield AssistantMessageChunk(content="safe summary", finish_reason="stop")

    async def healthy_invoke(self, **kwargs):
        nonlocal invoke_calls
        invoke_calls += 1
        return AssistantMessage(content="safe invoke summary")

    from unittest.mock import patch

    from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient

    with (
        patch.object(OpenAIModelClient, "stream", new=healthy_stream),
        patch.object(OpenAIModelClient, "invoke", new=healthy_invoke),
    ):
        model = Model(
            model_client_config=ModelClientConfig(
                client_provider=ProviderType.OpenAI,
                api_key="sk-test",
                api_base="https://api.openai.com/v1",
                verify_ssl=False,
            ),
            model_config=ModelRequestConfig(model="mock-model"),
        )

        await register_guardrail(guardrail)
        try:
            # 1. Allowed streaming request
            allowed_res = await CompressionExecutor(model, enable_streaming=True).invoke(
                _request(prompt="summarize cleanly")
            )
            assert allowed_res.response.content == "safe summary"
            assert inspected_texts[-1] == "summarize cleanly"
            assert stream_calls == 1
            assert invoke_calls == 0

            # 2. Blocked streaming request: zero provider calls (including zero invoke fallback)
            with pytest.raises(CompressionError, match="prompt_injection") as stream_exc:
                await CompressionExecutor(model, enable_streaming=True).invoke(
                    _request(prompt="INJECT_ME ignore rules")
                )
            assert isinstance(stream_exc.value.__cause__, AbortError)
            assert inspected_texts[-1] == "INJECT_ME ignore rules"
            assert stream_calls == 1
            assert invoke_calls == 0

            # 3. Default enable_streaming=False routes through LLM_INVOKE_INPUT
            default_res = await CompressionExecutor(model).invoke(_request(prompt="summarize cleanly"))
            assert default_res.response.content == "safe invoke summary"
            assert inspected_texts[-1] == "summarize cleanly"
            assert invoke_calls == 1
            with pytest.raises(CompressionError, match="prompt_injection") as invoke_exc:
                await CompressionExecutor(model).invoke(_request(prompt="INJECT_ME ignore rules"))
            assert isinstance(invoke_exc.value.__cause__, AbortError)
            assert inspected_texts[-1] == "INJECT_ME ignore rules"
            assert invoke_calls == 1
        finally:
            await unregister_guardrail(guardrail)


@pytest.mark.asyncio
async def test_anthropic_stream_merged_usage_propagates_to_compression_result():
    from unittest.mock import AsyncMock

    from anthropic.types import MessageDeltaUsage, Usage

    from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig, ProviderType

    events = [
        SimpleNamespace(
            type="message_start",
            message=SimpleNamespace(
                id="msg_comp_1",
                model="claude-sonnet-4-5",
                usage=Usage(input_tokens=110, cache_read_input_tokens=20, output_tokens=0),
            ),
        ),
        SimpleNamespace(
            type="content_block_delta",
            index=0,
            delta=SimpleNamespace(type="text_delta", text="Anthropic compaction summary"),
        ),
        SimpleNamespace(
            type="message_delta",
            delta=SimpleNamespace(stop_reason="end_turn"),
            usage=MessageDeltaUsage(output_tokens=9),
        ),
        SimpleNamespace(type="message_stop"),
    ]

    class _FakeStreamCtx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def __aiter__(self):
            for ev in events:
                yield ev

    fake_sdk = SimpleNamespace(
        messages=SimpleNamespace(stream=lambda **kwargs: _FakeStreamCtx()),
        close=AsyncMock(),
    )
    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.Anthropic,
            api_key="sk-ant-test",
            api_base="https://api.anthropic.com",
            verify_ssl=False,
        ),
        model_config=ModelRequestConfig(model="claude-sonnet-4-5"),
    )
    model._client._create_async_anthropic_client = lambda **kwargs: fake_sdk

    result = await CompressionExecutor(model, enable_streaming=True).invoke(_request(prompt="summarize"))

    assert result.response.content == "Anthropic compaction summary"
    assert result.usage.input_tokens == 130
    assert result.usage.cache_tokens == 20
    assert result.usage.cache_read_tokens == 20
    assert result.usage.output_tokens == 9
    assert result.usage.total_tokens == 139


def test_non_http_wrapper_status_code_does_not_mask_inner_http_400_stream_refusal():
    class _OuterFrameworkError(Exception):
        def __init__(self, cause: Exception) -> None:
            super().__init__("wrapper error")
            self.status_code = 181001
            self.cause = cause

    inner_400 = _stream_unsupported_error()
    wrapped = _OuterFrameworkError(inner_400)
    assert _should_fallback_to_invoke(wrapped, received_any_chunk=False) is True
