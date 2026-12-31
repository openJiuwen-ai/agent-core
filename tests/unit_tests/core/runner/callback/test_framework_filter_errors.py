# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for filter exception handling in AsyncCallbackFramework."""

import pytest

from openjiuwen.core.runner.callback.enums import FilterAction, HookType
from openjiuwen.core.runner.callback.errors import AbortError
from openjiuwen.core.runner.callback.filters import EventFilter
from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework
from openjiuwen.core.runner.callback.models import FilterResult


class _RaisingFilter(EventFilter):
    """Test EventFilter that raises a configured exception."""

    def __init__(self, exc: Exception, *, only_callback_name: str | None = None):
        super().__init__(name="raising_filter")
        self._exc = exc
        self._only_callback_name = only_callback_name

    async def filter(self, event, callback, *args, **kwargs):
        """Raise the configured exception when invoked for the target callback."""
        _ = (event, args, kwargs)
        if self._only_callback_name is None or callback.__name__ == self._only_callback_name:
            raise self._exc
        return FilterResult(action=FilterAction.CONTINUE)


class TestCallbackFrameworkFilterErrors:
    """Verify filter exceptions do not trigger UnboundLocalError on start_time."""

    @pytest.mark.asyncio
    @staticmethod
    async def test_trigger_filter_abort_error_propagates_without_unbound_local():
        """AbortError raised inside a filter propagates cleanly with metrics and error hooks recorded."""
        framework = AsyncCallbackFramework(enable_metrics=True, enable_logging=False)
        errors_seen = []

        @framework.on("evt_abort")
        async def sample_cb():
            return "ok"

        async def on_error(err, *args, **kwargs):
            _ = (args, kwargs)
            errors_seen.append(err)

        framework.add_hook("evt_abort", HookType.ERROR, on_error)
        framework.add_filter("evt_abort", _RaisingFilter(AbortError("blocked by filter")))

        with pytest.raises(AbortError, match="blocked by filter"):
            await framework.trigger("evt_abort")

        assert len(errors_seen) == 1
        assert isinstance(errors_seen[0], AbortError)
        metrics = framework.get_metrics("evt_abort", "sample_cb")
        assert metrics["evt_abort:sample_cb"]["error_count"] == 1

    @pytest.mark.asyncio
    @staticmethod
    async def test_trigger_filter_exception_isolated_and_runs_subsequent_callbacks():
        """Regular Exception raised inside a filter is isolated and does not abort later callbacks."""
        framework = AsyncCallbackFramework(enable_metrics=True, enable_logging=False)
        errors_seen = []

        @framework.on("evt_err", priority=10)
        async def first_cb():
            return "first"

        @framework.on("evt_err", priority=5)
        async def second_cb():
            return "second"

        async def on_error(err, *args, **kwargs):
            _ = (args, kwargs)
            errors_seen.append(err)

        framework.add_hook("evt_err", HookType.ERROR, on_error)
        framework.add_filter(
            "evt_err",
            _RaisingFilter(RuntimeError("filter boom"), only_callback_name="first_cb"),
        )

        results = await framework.trigger("evt_err")

        assert results == ["second"]
        assert len(errors_seen) == 1
        assert isinstance(errors_seen[0], RuntimeError)

    @pytest.mark.asyncio
    @staticmethod
    async def test_trigger_generator_filter_exception_isolated_without_unbound_local():
        """Filter exception in trigger_generator does not crash with UnboundLocalError."""
        framework = AsyncCallbackFramework(enable_metrics=True, enable_logging=False)
        errors_seen = []

        @framework.on("evt_gen", priority=10)
        async def first_gen():
            yield "first"

        @framework.on("evt_gen", priority=5)
        async def second_gen():
            yield "second"

        async def on_error(err, *args, **kwargs):
            _ = (args, kwargs)
            errors_seen.append(err)

        framework.add_hook("evt_gen", HookType.ERROR, on_error)
        framework.add_filter(
            "evt_gen",
            _RaisingFilter(RuntimeError("gen filter boom"), only_callback_name="first_gen"),
        )

        yielded = [item async for item in framework.trigger_generator("evt_gen")]

        assert yielded == ["second"]
        assert len(errors_seen) == 1
        assert isinstance(errors_seen[0], RuntimeError)
