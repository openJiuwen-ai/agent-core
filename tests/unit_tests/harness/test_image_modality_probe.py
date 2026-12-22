# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for the read_file image-modality probe."""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from openjiuwen.harness import image_modality_probe
from openjiuwen.harness.image_modality_probe import (
    get_cached_image_support,
    get_declared_image_support,
    probe_cache_key,
    probe_image_support,
    reset_image_support_cache,
    schedule_image_support_probe,
)
from openjiuwen.core.foundation.llm.call_scope import (
    is_llm_observation_suppressed,
)


class _FakeClientConfig:
    def __init__(self, api_base: str, api_mode: str | None = None) -> None:
        self.api_base = api_base
        self.api_mode = api_mode


class _FakeModelConfig:
    def __init__(self, model_name: str) -> None:
        self.model_name = model_name


class _FakeResponse:
    def __init__(
        self,
        content: Any,
        finish_reason: str = "stop",
        reasoning_content: str | None = None,
    ) -> None:
        self.content = content
        self.finish_reason = finish_reason
        self.reasoning_content = reasoning_content


def _make_llm(
    *,
    api_base: str = "http://localhost:4000/v1",
    model_name: str = "openai/GLM-5",
    invoke: Any = None,
    api_mode: str | None = None,
) -> Any:
    llm = type("_FakeModel", (), {})()
    llm.model_client_config = _FakeClientConfig(api_base, api_mode)
    llm.model_config = _FakeModelConfig(model_name)
    llm.invoke = invoke if invoke is not None else AsyncMock(return_value=_FakeResponse("red"))
    return llm


@pytest.fixture(autouse=True)
def _clean_cache():
    reset_image_support_cache()
    yield
    reset_image_support_cache()


def test_probe_cache_key_needs_model_name() -> None:
    assert probe_cache_key(_make_llm()) == ("http://localhost:4000/v1", "openai/GLM-5", "chat")
    assert probe_cache_key(_make_llm(model_name="  ")) is None


@pytest.mark.asyncio
async def test_image_support_is_cached_per_api_mode() -> None:
    chat = _make_llm(api_mode="chat_completions")
    responses = _make_llm(api_mode="responses", invoke=AsyncMock(return_value=_FakeResponse("I can't see images")))

    assert await probe_image_support(chat) is True
    assert await probe_image_support(responses) is False

    assert get_cached_image_support(_make_llm()) is True, "an unset api_mode is Chat"
    assert get_cached_image_support(responses) is False
    responses.invoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_probe_uses_small_budget_and_disables_thinking() -> None:
    invoke = AsyncMock(return_value=_FakeResponse("Red"))
    llm = _make_llm(invoke=invoke)

    assert await probe_image_support(llm) is True

    kwargs = invoke.await_args.kwargs
    assert kwargs["max_tokens"] == image_modality_probe._IMAGE_MODALITY_PROBE_MAX_TOKENS
    # Small enough to cap a reasoning model, roomy enough that a short preamble
    # before the color does not truncate the answer.
    assert 8 < kwargs["max_tokens"] <= 64
    assert kwargs["extra_body"] == image_modality_probe._THINKING_DISABLED_EXTRA_BODY


@pytest.mark.asyncio
async def test_probe_result_is_cached_per_endpoint_and_model() -> None:
    invoke = AsyncMock(return_value=_FakeResponse("red"))
    llm = _make_llm(invoke=invoke)

    assert await probe_image_support(llm) is True
    assert await probe_image_support(llm) is True
    assert invoke.await_count == 1
    assert get_cached_image_support(llm) is True

    other = _make_llm(model_name="other-model", invoke=AsyncMock(return_value=_FakeResponse("blue")))
    assert get_cached_image_support(other) is None
    assert await probe_image_support(other) is False


@pytest.mark.asyncio
async def test_probe_retries_without_vendor_switches() -> None:
    observation_states: list[bool] = []

    async def invoke_probe(*_args: Any, **_kwargs: Any) -> _FakeResponse:
        observation_states.append(is_llm_observation_suppressed())
        if len(observation_states) == 1:
            raise TypeError("unknown field: thinking")
        return _FakeResponse("red")

    invoke = AsyncMock(side_effect=invoke_probe)
    llm = _make_llm(invoke=invoke)

    assert await probe_image_support(llm) is True
    assert invoke.await_count == 2
    assert "extra_body" not in invoke.await_args.kwargs
    assert observation_states == [True, True]
    assert not is_llm_observation_suppressed()


@pytest.mark.asyncio
async def test_probe_without_content_is_inconclusive() -> None:
    llm = _make_llm(invoke=AsyncMock(return_value=_FakeResponse("   ")))

    assert await probe_image_support(llm) is None
    assert get_cached_image_support(llm) is None


@pytest.mark.asyncio
async def test_probe_truncated_before_the_color_is_inconclusive() -> None:
    """A capable model cut off mid-answer must not be cached as image-blind."""
    truncated = _FakeResponse("The image is a solid block of colo", finish_reason="length")
    llm = _make_llm(invoke=AsyncMock(return_value=truncated))

    assert await probe_image_support(llm) is None
    assert get_cached_image_support(llm) is None


@pytest.mark.asyncio
async def test_probe_naming_the_color_wins_over_truncation() -> None:
    """Hitting the budget after naming the color is still a conclusive yes."""
    answered = _FakeResponse("It is red, a solid block of", finish_reason="length")
    llm = _make_llm(invoke=AsyncMock(return_value=answered))

    assert await probe_image_support(llm) is True
    assert get_cached_image_support(llm) is True


@pytest.mark.asyncio
async def test_probe_accepts_color_from_reasoning_when_answer_is_truncated() -> None:
    """Mandatory reasoning may consume the budget after already inspecting the image."""
    answered = _FakeResponse(
        "",
        finish_reason="length",
        reasoning_content="The image is a solid red square. The answer should be Red.",
    )
    llm = _make_llm(invoke=AsyncMock(return_value=answered))

    assert await probe_image_support(llm) is True
    assert get_cached_image_support(llm) is True


@pytest.mark.asyncio
async def test_probe_timeout_is_inconclusive_and_not_cached(monkeypatch) -> None:
    """A transiently slow image endpoint must not be cached as image-blind."""

    async def _timeout(*_args: Any, **_kwargs: Any) -> _FakeResponse:
        raise asyncio.TimeoutError

    monkeypatch.setattr(image_modality_probe, "_invoke_probe", _timeout)
    llm = _make_llm()

    assert await probe_image_support(llm) is None
    assert get_cached_image_support(llm) is None


@pytest.mark.asyncio
async def test_probe_answering_another_color_is_unsupported() -> None:
    """A complete answer that never names the color is a real negative."""
    llm = _make_llm(invoke=AsyncMock(return_value=_FakeResponse("blue")))

    assert await probe_image_support(llm) is False
    assert get_cached_image_support(llm) is False


def test_schedule_outside_a_running_loop_is_a_no_op() -> None:
    """Configuration can happen off-loop; there is nothing to schedule onto."""
    invoke = AsyncMock(return_value=_FakeResponse("red"))
    llm = _make_llm(invoke=invoke)

    schedule_image_support_probe(llm)

    assert not image_modality_probe._probe_tasks
    invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_probe_rejection_is_cached_as_unsupported() -> None:
    llm = _make_llm(invoke=AsyncMock(side_effect=ValueError("no endpoints found that support image input")))

    assert await probe_image_support(llm) is False
    assert get_cached_image_support(llm) is False


@pytest.mark.asyncio
async def test_probe_recognizes_not_a_multimodal_model_without_retry() -> None:
    invoke = AsyncMock(
        side_effect=ValueError(
            "API returned error 400: Qwen3-235B-A22B-W8A8 "
            "is not a multimodal model"
        )
    )
    llm = _make_llm(invoke=invoke)

    assert await probe_image_support(llm) is False
    assert get_cached_image_support(llm) is False
    assert invoke.await_count == 1


@pytest.mark.asyncio
async def test_scheduled_probe_runs_once_and_fills_cache() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_invoke(*_args: Any, **_kwargs: Any) -> _FakeResponse:
        started.set()
        await release.wait()
        return _FakeResponse("red")

    invoke = AsyncMock(side_effect=_slow_invoke)
    llm = _make_llm(invoke=invoke)

    schedule_image_support_probe(llm)
    schedule_image_support_probe(llm)
    await started.wait()
    # Nothing is blocked on the verdict while the probe is in flight.
    assert get_cached_image_support(llm) is None

    release.set()
    await asyncio.gather(*image_modality_probe._probe_tasks.values())

    assert invoke.await_count == 1
    assert get_cached_image_support(llm) is True


@pytest.mark.asyncio
async def test_scheduled_probe_skips_cached_endpoint() -> None:
    invoke = AsyncMock(return_value=_FakeResponse("red"))
    llm = _make_llm(invoke=invoke)
    image_modality_probe._probe_results[probe_cache_key(llm)] = False

    schedule_image_support_probe(llm)

    assert not image_modality_probe._probe_tasks
    invoke.assert_not_awaited()


def test_probe_on_a_model_group_runs_on_its_own_router() -> None:
    """A group model is probed through a scoped copy; the original config stays untouched."""
    from openjiuwen.core.foundation.llm.schema.config import (
        IntelliRouterConfig,
        ModelClientConfig,
        ModelRequestConfig,
    )
    from openjiuwen.harness.image_modality_probe import _isolated_probe_model

    router = IntelliRouterConfig(model_group_id="mgp_1")
    client_config = ModelClientConfig(
        client_provider="intelli_router",
        intelli_router=router,
    )
    llm = _make_llm()
    llm.model_client_config = client_config
    llm.model_config = ModelRequestConfig(model="*")

    probe_llm = _isolated_probe_model(llm)

    assert probe_llm is not llm
    probe_router = probe_llm.model_client_config.intelli_router
    assert probe_router.router_scope == "image_modality_probe"
    assert probe_router.model_group_id == "mgp_1"
    assert client_config.intelli_router.router_scope is None, "the original config is not mutated"
    assert llm.model_client_config is client_config


def test_probe_on_a_plain_model_uses_it_as_is() -> None:
    """A non-group model has no shared router state, so it is probed directly."""
    from openjiuwen.harness.image_modality_probe import _isolated_probe_model

    llm = _make_llm()

    assert _isolated_probe_model(llm) is llm


@pytest.mark.parametrize(
    ("declared", "expected"),
    [(True, True), (False, False), (None, None), ("true", None), (1, None)],
)
def test_get_declared_image_support_accepts_only_bool(
    declared: Any,
    expected: bool | None,
) -> None:
    llm = _make_llm()
    llm.model_client_config.supports_vision = declared

    assert get_declared_image_support(llm) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [False, True])
async def test_scheduled_probe_skips_model_with_declared_supports_vision(
    declared: bool,
) -> None:
    invoke = AsyncMock(return_value=_FakeResponse("red"))
    llm = _make_llm(invoke=invoke)
    llm.model_client_config.supports_vision = declared

    schedule_image_support_probe(llm)

    assert not image_modality_probe._probe_tasks
    assert get_cached_image_support(llm) is None
    invoke.assert_not_awaited()
