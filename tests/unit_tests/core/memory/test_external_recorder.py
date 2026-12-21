# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for external memory observability protocols."""

from __future__ import annotations

import pytest

from openjiuwen.core.memory.external import MemoryProvider, NoopRecorder, NoopSpanHandle, Recorder, SpanHandle


class MinimalProvider(MemoryProvider):
    @property
    def name(self) -> str:
        return "minimal"

    def is_available(self) -> bool:
        return True

    async def initialize(self, **kwargs) -> None:
        pass

    def get_tool_schemas(self) -> list[dict]:
        return []

    async def handle_tool_call(self, tool_name: str, args: dict) -> str:
        return ""

    async def prefetch(self, query: str, **kwargs) -> str:
        return ""

    async def sync_turn(self, user_msg: str, assistant_msg: str, **kwargs) -> None:
        pass


def test_noop_recorder_ignores_all_arguments():
    recorder = NoopRecorder()
    assert isinstance(recorder, Recorder)

    handle = recorder.start_span("memory.test", {"ignored": True})
    assert isinstance(handle, NoopSpanHandle)
    assert isinstance(handle, SpanHandle)
    recorder.add_event("memory.event", {"ignored": 1})
    handle.add_event("span.event", {"ignored": 2.5})
    handle.end({"ignored": False})


def test_noop_span_handle_context_manager_propagates_exceptions():
    handle = NoopSpanHandle()
    with pytest.raises(RuntimeError, match="boom"), handle as entered:
        assert entered is handle
        raise RuntimeError("boom")


def test_memory_provider_observability_flag_defaults_false():
    assert MemoryProvider.supports_memory_observability is False
    assert MinimalProvider().supports_memory_observability is False

    class ObservingProvider(MinimalProvider):
        supports_memory_observability = True

    assert ObservingProvider().supports_memory_observability is True
