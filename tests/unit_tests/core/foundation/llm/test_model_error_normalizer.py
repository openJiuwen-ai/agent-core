# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Canonical normalization of provider model-call failures."""

from __future__ import annotations

import json

import aiohttp
import httpx
import pytest
from pydantic import BaseModel, ValidationError

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error
from openjiuwen.core.runner.callback.errors import AbortError
from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig, ProviderType
from openjiuwen.core.foundation.llm.model_error_normalizer import (
    MODEL_AUTH_FAILED,
    MODEL_BAD_REQUEST,
    MODEL_BALANCE_INSUFFICIENT,
    MODEL_CALL_FAILED,
    MODEL_CONTENT_BLOCKED,
    MODEL_CONTEXT_LENGTH,
    MODEL_DAILY_QUOTA_EXHAUSTED,
    MODEL_NOT_FOUND,
    MODEL_PERMISSION_DENIED,
    MODEL_RATE_LIMITED,
    MODEL_RELOGIN_REQUIRED,
    MODEL_UPSTREAM_UNAVAILABLE,
    MODEL_USAGE_QUOTA_EXHAUSTED,
    REQUEST_TOO_LARGE,
    annotate_model_error,
    classify_model_error_facts,
    extract_model_error_facts,
    model_error_code_from_exception,
)


def _provider_exc(name: str, message: str, **attrs):
    exc = type(name, (Exception,), {})(message)
    for key, value in attrs.items():
        setattr(exc, key, value)
    return exc


def _canonical(exc) -> str:
    return classify_model_error_facts(extract_model_error_facts(exc))


def _model_with_invoke(invoke_fn) -> Model:
    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client.invoke = invoke_fn
    return model


def _model_with_stream(stream_fn) -> Model:
    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            stream_first_chunk_timeout=10.0,
            stream_idle_timeout=10.0,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client.stream = stream_fn
    return model


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (
            _provider_exc(
                "AuthenticationError",
                "Error code: 401 - invalid token",
                status_code=401,
                code="401",
            ),
            MODEL_AUTH_FAILED,
        ),
        (
            _provider_exc(
                "PermissionDeniedError",
                "Error code: 403 - sensitive",
                status_code=403,
                body={"error": {"code": "ModelArts.81011", "message": "Input text May contain sensitive information"}},
            ),
            MODEL_CONTENT_BLOCKED,
        ),
        (
            _provider_exc(
                "PermissionDeniedError",
                "Error code: 403 - forbidden",
                status_code=403,
                body={"error": {"message": "forbidden"}},
            ),
            MODEL_PERMISSION_DENIED,
        ),
        (
            _provider_exc(
                "RateLimitError",
                "Error code: 429 - too many requests",
                status_code=429,
                body={"error": {"code": "ModelArts.81101", "message": "Too many requests"}},
            ),
            MODEL_RATE_LIMITED,
        ),
        (
            _provider_exc(
                "RateLimitError",
                "Error code: 429 - daily quota exhausted",
                status_code=429,
                body={"error": {"code": "APIG.0308", "message": "Daily quota exhausted"}},
            ),
            MODEL_DAILY_QUOTA_EXHAUSTED,
        ),
        (
            _provider_exc("RateLimitError", "今日免费模型额度已用完", status_code=429),
            MODEL_DAILY_QUOTA_EXHAUSTED,
        ),
        (
            _provider_exc("BadRequestError", "今日免费模型额度不足", status_code=400),
            MODEL_DAILY_QUOTA_EXHAUSTED,
        ),
        (
            _provider_exc("PermissionDeniedError", "今日的免费模型使用额度不足", status_code=403),
            MODEL_DAILY_QUOTA_EXHAUSTED,
        ),
        (
            _provider_exc("APIStatusError", "Error code: 402 - Insufficient Balance", status_code=402),
            MODEL_BALANCE_INSUFFICIENT,
        ),
        (
            _provider_exc(
                "RateLimitError",
                "Error code: 429 - You have exceeded the weekly usage quota. It will reset at tomorrow.",
                status_code=429,
            ),
            MODEL_USAGE_QUOTA_EXHAUSTED,
        ),
        (
            _provider_exc("RateLimitError", "Usage quota exceeded", status_code=429),
            MODEL_USAGE_QUOTA_EXHAUSTED,
        ),
        (
            _provider_exc("BadRequestError", "Usage quota exceeded", status_code=400),
            MODEL_USAGE_QUOTA_EXHAUSTED,
        ),
        (
            _provider_exc("PermissionDeniedError", "Usage quota exceeded", status_code=403),
            MODEL_USAGE_QUOTA_EXHAUSTED,
        ),
        (
            _provider_exc(
                "BadRequestError",
                "Error code: 400 - maximum context length is 128000 tokens",
                status_code=400,
            ),
            MODEL_CONTEXT_LENGTH,
        ),
        (
            _provider_exc(
                "BadRequestError",
                "Error code: 400 - prompt length 200000 must less than the maximum input length",
                status_code=400,
                body={"error": {"code": "ModelArts.81001", "message": "prompt length exceeded"}},
            ),
            MODEL_CONTEXT_LENGTH,
        ),
        (
            _provider_exc("APIStatusError", "Error code: 413 - request entity too large", status_code=413),
            REQUEST_TOO_LARGE,
        ),
        (_provider_exc("RequestTooLargeError", "request too large"), REQUEST_TOO_LARGE),
        (
            _provider_exc(
                "NotFoundError",
                "Error code: 404 - model not found",
                status_code=404,
                body={"error": {"code": "ModelArts.81004", "message": "model not enabled"}},
            ),
            MODEL_NOT_FOUND,
        ),
        (_provider_exc("InternalServerError", "Error code: 500 - internal error", status_code=500), MODEL_UPSTREAM_UNAVAILABLE),
        (_provider_exc("OverloadedError", "overloaded", status_code=529, type="overloaded_error"), MODEL_UPSTREAM_UNAVAILABLE),
        (
            _provider_exc(
                "BadRequestError",
                "Error code: 400 - invalid request",
                status_code=400,
                body={"error": {"type": "invalid_request_error", "message": "bad input"}},
            ),
            MODEL_BAD_REQUEST,
        ),
        (
            _provider_exc(
                "AuthenticationError",
                "authentication failed after token refresh",
                status_code=401,
                relogin_required=True,
            ),
            MODEL_RELOGIN_REQUIRED,
        ),
        (
            _provider_exc(
                "BadRequestError",
                "Error code: 400 - the content of image_url.url field is unsafe",
                status_code=400,
            ),
            "image_url_unsafe",
        ),
    ],
)
def test_provider_facts_map_to_canonical_codes(exc, expected):
    assert _canonical(exc) == expected


def test_unknown_provider_failure_falls_back_to_model_call_failed():
    wrapped = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="provider failure",
        cause=_provider_exc("APIStatusError", "unexpected provider failure"),
    )
    assert model_error_code_from_exception(wrapped) == MODEL_CALL_FAILED


def test_explicit_details_code_is_preserved():
    error = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="repeated",
        details={"code": "model_repeated_output"},
    )
    assert annotate_model_error(error) is error
    assert error.details["code"] == "model_repeated_output"


@pytest.mark.parametrize(
    ("outer_code", "expected"),
    [("llm_request_timeout", "llm_request_timeout"), ("internal_error", MODEL_RATE_LIMITED)],
)
def test_model_error_chain_prefers_outer_explicit_code_and_skips_placeholders(outer_code, expected):
    cause = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="rate limited",
        details={"code": MODEL_RATE_LIMITED},
    )
    error = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="model request failed",
        details={"code": outer_code},
        cause=cause,
    )
    assert model_error_code_from_exception(error) == expected
    assert extract_model_error_facts(error).explicit_code == expected


def test_non_model_wrapper_does_not_shadow_model_code_or_provider_facts():
    provider = _provider_exc("RateLimitError", "rate limited", status_code=429)
    cause = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="model request failed",
        details={"error_code": "llm_request_timeout"},
        cause=provider,
    )
    wrapper = build_error(
        StatusCode.CONTEXT_EXECUTION_ERROR,
        error_msg="outer context",
        details={"code": "tool_custom_error"},
        cause=cause,
    )
    assert model_error_code_from_exception(wrapper) == "llm_request_timeout"
    assert extract_model_error_facts(wrapper).status_code == 429


def test_outer_model_stage_takes_precedence_over_inner_model_code():
    cause = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="rate limited",
        details={"code": MODEL_RATE_LIMITED},
    )
    error = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="stream timeout",
        details={"stage": "first_chunk"},
        cause=cause,
    )
    assert model_error_code_from_exception(error) == "llm_first_chunk_timeout"


@pytest.mark.parametrize(
    ("details", "expected"),
    [({"stage": "idle_chunk"}, "llm_idle_chunk_timeout"), ({}, MODEL_RATE_LIMITED)],
)
def test_wrapper_code_cannot_mask_model_stage_or_provider_status(details, expected):
    cause = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="model request failed",
        details=details,
        cause=_provider_exc("APIStatusError", "upstream failure", status_code=429),
    )
    wrapper = build_error(
        StatusCode.CONTEXT_EXECUTION_ERROR,
        error_msg="outer context",
        details={"code": "tool_custom_error"},
        cause=cause,
    )
    assert model_error_code_from_exception(wrapper) == expected
    assert extract_model_error_facts(wrapper).status_code == 429


def test_timeout_stage_details_derive_timeout_code():
    error = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="LLM stream timeout",
        details={"stage": "idle_chunk", "call_id": "call"},
    )
    assert model_error_code_from_exception(error) == "llm_idle_chunk_timeout"
    assert annotate_model_error(error) is error
    assert "code" not in error.details


def test_annotate_wraps_raw_provider_exception_into_framework_error():
    raw = _provider_exc("AuthenticationError", "Error code: 401 - invalid token", status_code=401)
    annotated = annotate_model_error(raw)
    assert isinstance(annotated, BaseError)
    assert annotated.details["code"] == MODEL_AUTH_FAILED
    assert annotated.__cause__ is raw


def test_non_model_exception_returns_no_canonical_code():
    assert model_error_code_from_exception(ValueError("tool failed")) is None


def test_tool_http_exceptions_are_not_model_errors():
    request = httpx.Request("GET", "http://example.com")
    for status in (404, 429, 500):
        response = httpx.Response(status, request=request)
        exc = httpx.HTTPStatusError("tool http failure", request=request, response=response)
        assert model_error_code_from_exception(exc) is None

    request_info = aiohttp.RequestInfo(
        url=aiohttp.client.URL("http://example.com"),
        method="GET",
        headers={},
        real_url=aiohttp.client.URL("http://example.com"),
    )
    response_error = aiohttp.ClientResponseError(
        request_info=request_info,
        history=(),
        status=429,
        message="Too Many Requests",
    )
    assert model_error_code_from_exception(response_error) is None

    tool_error = _provider_exc("ToolProviderError", "tool failed", code="E_TOOL", status=429)
    assert model_error_code_from_exception(tool_error) is None


def test_untrusted_explicit_code_on_non_model_error_is_ignored():
    error = build_error(
        StatusCode.CONTEXT_EXECUTION_ERROR,
        error_msg="tool failed",
        details={"code": "tool_custom_error"},
    )
    assert model_error_code_from_exception(error) is None

    mislabeled = build_error(
        StatusCode.MODEL_CONFIG_ERROR,
        error_msg="local config error",
        details={"code": "model_auth_failed"},
    )
    assert model_error_code_from_exception(mislabeled) is None


def test_guardrail_abort_explicit_code_is_preserved():
    cause = build_error(
        StatusCode.CONTEXT_EXECUTION_ERROR,
        error_msg="repeated tool loop",
        details={"code": "context_loop_guard_aborted"},
    )
    assert model_error_code_from_exception(AbortError("loop", cause=cause)) == "context_loop_guard_aborted"


def test_annotate_leaves_non_provider_exceptions_unchanged():
    class _Payload(BaseModel):
        value: int

    try:
        _Payload(value="not-int")
    except ValidationError as validation_error:
        validation_error_exc = validation_error
    else:  # pragma: no cover - construction must raise
        raise AssertionError("ValidationError was not raised")

    for exc in (
        TypeError("bad argument"),
        json.JSONDecodeError("bad json", "doc", 0),
        validation_error_exc,
    ):
        assert annotate_model_error(exc) is exc
        assert model_error_code_from_exception(exc) is None


@pytest.mark.parametrize(
    "status",
    [
        StatusCode.MODEL_CONFIG_ERROR,
        StatusCode.MODEL_SERVICE_CONFIG_ERROR,
        StatusCode.MODEL_INVOKE_PARAM_ERROR,
    ],
)
def test_local_config_error_is_not_labeled_as_model_call_failed(status):
    error = build_error(status, error_msg="local configuration error")
    assert annotate_model_error(error) is error
    assert error.details is None
    assert model_error_code_from_exception(error) is None


def test_unicode_digit_status_does_not_raise():
    exc = _provider_exc("APIStatusError", "odd status", status_code="\u00b2")
    facts = extract_model_error_facts(exc)
    assert facts.status_code is None
    assert classify_model_error_facts(facts) == MODEL_CALL_FAILED


def test_annotate_sets_code_on_framework_error_without_details():
    error = build_error(StatusCode.MODEL_CALL_FAILED, error_msg="bad request")
    error.__cause__ = _provider_exc("BadRequestError", "Error code: 400 - invalid", status_code=400)
    annotate_model_error(error)
    assert error.details["code"] == MODEL_BAD_REQUEST


@pytest.mark.asyncio
async def test_model_invoke_propagates_non_provider_exception_type():
    async def invoke(**kwargs):
        raise TypeError("bad argument")

    model = _model_with_invoke(invoke)
    with pytest.raises(TypeError, match="bad argument"):
        await model.invoke(messages=[])


@pytest.mark.asyncio
async def test_model_stream_propagates_non_provider_exception_type():
    async def stream(**kwargs):
        raise json.JSONDecodeError("bad json", "doc", 0)
        yield  # pragma: no cover

    model = _model_with_stream(stream)
    with pytest.raises(json.JSONDecodeError):
        async for _ in model.stream(messages=[]):
            pass


@pytest.mark.asyncio
async def test_model_invoke_annotates_provider_exception():
    async def invoke(**kwargs):
        raise _provider_exc("AuthenticationError", "Error code: 401 - invalid token", status_code=401)

    model = _model_with_invoke(invoke)
    with pytest.raises(BaseError) as exc_info:
        await model.invoke(messages=[])
    assert exc_info.value.details["code"] == MODEL_AUTH_FAILED


@pytest.mark.asyncio
async def test_model_stream_annotates_provider_exception():
    async def stream(**kwargs):
        raise _provider_exc("RateLimitError", "Error code: 429 - too many requests", status_code=429)
        yield  # pragma: no cover

    model = _model_with_stream(stream)
    with pytest.raises(BaseError) as exc_info:
        async for _ in model.stream(messages=[]):
            pass
    assert exc_info.value.details["code"] == MODEL_RATE_LIMITED


@pytest.mark.asyncio
async def test_model_invoke_keeps_explicit_details_code():
    async def invoke(**kwargs):
        raise build_error(
            StatusCode.MODEL_CALL_FAILED,
            error_msg="repeated",
            details={"code": "model_repeated_output"},
        )

    model = _model_with_invoke(invoke)
    with pytest.raises(BaseError) as exc_info:
        await model.invoke(messages=[])
    assert exc_info.value.details["code"] == "model_repeated_output"
