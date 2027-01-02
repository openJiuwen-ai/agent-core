# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ModelBackupRail: which model-call failures switch to the backup model."""

from unittest.mock import MagicMock

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.foundation.llm.utils.responses_utils import (
    OpenAIAccountResponsesError,
    ResponsesStreamInterruptedError,
)
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.core.single_agent.rail.model_backup import ModelBackupRail


def _failure(cause: Exception) -> Exception:
    return build_error(StatusCode.MODEL_CALL_FAILED, error_msg=str(cause), cause=cause)


def _broken_stream() -> Exception:
    return _failure(
        ResponsesStreamInterruptedError(
            "Responses stream connection was lost.", reason=ResponsesStreamInterruptedError.CONNECTION_LOST
        )
    )


def _ctx(exception: Exception) -> AgentCallbackContext:
    ctx = AgentCallbackContext(agent=MagicMock(), extra={})
    ctx.exception = exception
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("cause_only", [False, True])
async def test_a_cancelled_stream_switches_nothing(cause_only):
    backup = MagicMock()
    rail = ModelBackupRail([backup])
    cancelled = OpenAIAccountResponsesError("Responses stream was cancelled.", details={"should_retry": False})
    error = _failure(cancelled)
    if cause_only:
        error.__cause__ = None
        assert error.cause is cancelled
        assert error.__context__ is None
        assert error.__suppress_context__
    ctx = _ctx(error)

    await rail.on_model_exception(ctx)

    ctx.agent.set_llm.assert_not_called()
    assert not ctx.has_retry_request
    assert rail.index == 0


@pytest.mark.asyncio
async def test_a_suppressed_cancellation_does_not_hide_a_new_failure():
    backup = MagicMock()
    rail = ModelBackupRail([backup])
    error = RuntimeError("upstream 500")
    error.__context__ = OpenAIAccountResponsesError("Cancelled", details={"should_retry": False})
    error.__suppress_context__ = True
    ctx = _ctx(error)

    await rail.on_model_exception(ctx)

    ctx.agent.set_llm.assert_called_once_with(backup)
    assert ctx.has_retry_request


@pytest.mark.asyncio
async def test_a_broken_stream_another_rail_retries_keeps_the_model():
    backup = MagicMock()
    rail = ModelBackupRail([backup])
    ctx = _ctx(_broken_stream())
    ctx.request_retry(delay_seconds=0.5)

    await rail.on_model_exception(ctx)

    ctx.agent.set_llm.assert_not_called()
    assert ctx.consume_retry_request().delay_seconds == 0.5
    assert rail.index == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception",
    [_broken_stream(), _failure(RuntimeError("upstream 500"))],
    ids=["broken_stream_no_retry_left", "other_failure"],
)
async def test_other_failures_switch_to_the_backup(exception):
    backup = MagicMock()
    rail = ModelBackupRail([backup])
    ctx = _ctx(exception)

    await rail.on_model_exception(ctx)

    ctx.agent.set_llm.assert_called_once_with(backup)
    assert ctx.has_retry_request
    assert rail.index == 1
