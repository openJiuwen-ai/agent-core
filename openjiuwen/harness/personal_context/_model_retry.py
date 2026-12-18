# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Adapt the host's existing model-error rail to PCS model calls."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, cast

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import AssistantMessage, BaseMessage, Model
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, AgentRail
from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error


ModelRetryFactory = Callable[[], AgentRail | None]
_MAX_MODEL_OUTPUT_CHARS = 2_000_000


def model_request_error(error: Exception) -> BaseError:
    """Keep the provider error while forbidding content repair and downgrade."""
    if isinstance(error, BaseError):
        details = dict(error.details) if isinstance(error.details, Mapping) else {}
        details["fallback_allowed"] = False
        return build_error(
            error.status, msg=error.message, details=details, cause=error, **error.params,
        )
    return build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg=f"model request failed ({type(error).__name__})",
        details={"fallback_allowed": False},
        cause=error,
    )


async def invoke_model(
    model: Model,
    messages: list[BaseMessage],
    retry_factory: ModelRetryFactory | None,
) -> Any:
    """Use a fresh host rail per direct request, including concurrent requests."""
    if retry_factory is None:
        return await model.invoke(messages)
    retry_rail = retry_factory()
    ctx = AgentCallbackContext(agent=cast(Any, None))
    if retry_rail is not None:
        await retry_rail.before_invoke(ctx)
    while True:
        try:
            return await model.invoke(messages)
        except Exception as error:
            ctx.exception = error
            if retry_rail is not None:
                await retry_rail.on_model_exception(ctx)
            retry = ctx.consume_retry_request()
            if retry is None:
                raise model_request_error(error) from error
            await asyncio.sleep(retry.delay_seconds)


async def gather_model_requests(requests: Iterable[Awaitable[Any]]) -> list[Any]:
    """Drain sibling calls before a failed candidate releases its sandbox."""
    tasks = [asyncio.ensure_future(request) for request in requests]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def model_result_text(result: object) -> str:
    """Extract bounded text from a complete direct PCS model response."""

    reason = result.get("finish_reason") if isinstance(result, Mapping) else getattr(result, "finish_reason", None)
    if isinstance(reason, str) and reason.casefold() in {
        "length", "max_tokens", "max_output_tokens", "content_filter",
    }:
        raise build_error(
            StatusCode.MODEL_CALL_FAILED, error_msg="balanced model response was not completed",
            details={"fallback_allowed": False},
        )
    if isinstance(result, str):
        text = result
    elif isinstance(result, AssistantMessage):
        text = result.content
    elif isinstance(result, Mapping):
        text = result.get("output", result.get("content", result.get("result")))
    else:
        text = getattr(result, "output", getattr(result, "content", None))
    if not isinstance(text, str):
        raise build_error(
            StatusCode.MODEL_CALL_FAILED, error_msg="balanced model response has no textual result",
            details={"fallback_allowed": False},
        )
    text = text.strip()
    if len(text) > _MAX_MODEL_OUTPUT_CHARS:
        raise build_error(
            StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR,
            error_msg="balanced model output exceeds the configured size limit",
        )
    return text
