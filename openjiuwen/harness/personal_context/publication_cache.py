# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded per-consumer memoization of pure publication calculations."""

from collections import OrderedDict
from contextvars import ContextVar
from threading import Lock
from typing import Callable, TypeVar, cast

_T = TypeVar("_T")
_MAX_ENTRIES = 4096


publication_cache: ContextVar[Callable | None] = ContextVar("pcs_publication", default=None)


def make_publication_cache() -> Callable:
    entries: OrderedDict[tuple, object] = OrderedDict()
    lock = Lock()

    def lookup(key: tuple, build: Callable[[], _T]) -> _T:
        with lock:
            if key in entries:
                entries.move_to_end(key)
                return cast(_T, entries[key])
        value = build()
        with lock:
            entries[key] = value
            if len(entries) > _MAX_ENTRIES:
                entries.popitem(last=False)
        return value

    return lookup


def derived(key: tuple, build: Callable[[], _T]) -> _T:
    cache = publication_cache.get()
    return build() if cache is None else cache(key, build)
