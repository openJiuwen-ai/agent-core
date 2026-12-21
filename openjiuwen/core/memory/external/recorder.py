# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure protocol contracts for external memory observability."""

from __future__ import annotations

from collections.abc import Mapping
from types import TracebackType
from typing import Protocol, Self, runtime_checkable

RecorderAttributes = Mapping[str, str | int | float | bool]


@runtime_checkable
class SpanHandle(Protocol):
    """Own one child. Enter to activate it, or call end explicitly in finally."""

    def add_event(self, name: str, attributes: RecorderAttributes | None = None) -> None: ...

    def end(self, attributes: RecorderAttributes | None = None) -> None: ...

    def __enter__(self) -> Self: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None: ...


@runtime_checkable
class Recorder(Protocol):
    """Resolve the active operation on each call. Safe to retain across requests."""

    def start_span(self, name: str, attributes: RecorderAttributes | None = None) -> SpanHandle: ...

    def add_event(self, name: str, attributes: RecorderAttributes | None = None) -> None: ...


class NoopSpanHandle:
    def add_event(self, name: str, attributes: RecorderAttributes | None = None) -> None:
        pass

    def end(self, attributes: RecorderAttributes | None = None) -> None:
        pass

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None


class NoopRecorder:
    def start_span(self, name: str, attributes: RecorderAttributes | None = None) -> NoopSpanHandle:
        return NoopSpanHandle()

    def add_event(self, name: str, attributes: RecorderAttributes | None = None) -> None:
        pass
