from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import UserMessage
from openjiuwen.harness.personal_context._model_retry import gather_model_requests, invoke_model
from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error
from openjiuwen.harness.rails.model_anomaly_detection_rail import ModelAnomalyDetectionRail


@pytest.mark.asyncio
async def test_direct_retries_are_independent_for_concurrent_requests() -> None:
    attempts = {"one": 0, "two": 0}
    both_started = asyncio.Event()

    async def invoke(messages):
        key = messages[0].content
        attempts[key] += 1
        if attempts[key] == 1:
            if all(attempts.values()):
                both_started.set()
            await both_started.wait()
            raise build_error(StatusCode.MODEL_CALL_FAILED, error_msg="request timed out")
        return key

    model = SimpleNamespace(invoke=invoke)
    factory = lambda: ModelAnomalyDetectionRail(transient_max_retries=1, transient_base_delay_seconds=0)
    results = await gather_model_requests(
        invoke_model(model, [UserMessage(content=key)], factory) for key in attempts
    )
    assert results == ["one", "two"]
    assert attempts == {"one": 2, "two": 2}


@pytest.mark.asyncio
async def test_cancelling_retry_wait_does_not_start_another_request(monkeypatch) -> None:
    waiting = asyncio.Event()
    calls = 0

    async def invoke(messages):
        nonlocal calls
        calls += 1
        raise build_error(StatusCode.MODEL_CALL_FAILED, error_msg="request timed out")

    async def wait(_delay):
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("openjiuwen.harness.personal_context._model_retry.asyncio.sleep", wait)
    task = asyncio.create_task(invoke_model(
        SimpleNamespace(invoke=invoke), [UserMessage(content="one")], ModelAnomalyDetectionRail,
    ))
    await asyncio.wait_for(waiting.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_disabled_or_nonretryable_errors_are_terminal(enabled) -> None:
    calls = 0
    provider_error = RuntimeError("unauthorized")
    provider_error.status_code = 401
    original = build_error(StatusCode.MODEL_CALL_FAILED, error_msg="unauthorized", cause=provider_error)

    async def invoke(messages):
        nonlocal calls
        calls += 1
        raise original

    factory = ModelAnomalyDetectionRail if enabled else lambda: None
    with pytest.raises(BaseError, match="unauthorized") as raised:
        await invoke_model(SimpleNamespace(invoke=invoke), [UserMessage(content="one")], factory)
    assert calls == 1
    assert raised.value.status == original.status
    assert raised.value.cause is original
    assert raised.value.details["fallback_allowed"] is False


@pytest.mark.asyncio
async def test_failed_parallel_request_drains_siblings() -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def sibling():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def failed():
        await started.wait()
        raise RuntimeError("failed request")

    with pytest.raises(RuntimeError, match="failed request"):
        await gather_model_requests([sibling(), failed()])
    assert stopped.is_set()
