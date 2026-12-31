# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""A process-wide cache bounded by its number of entries and by the total size of its values.

Request building keeps results that the history would otherwise recompute on every request (fitted
tool images, a user PDF's text). Each cache is shared by every client in the process, so it holds a
lock, and is bounded by size as well as count, since one value can be large.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Callable, Generic, Hashable, Optional, TypeVar

_V = TypeVar("_V")


class BoundedCache(Generic[_V]):
    """A least-recently-used cache of at most ``max_entries`` values and ``max_size`` in all.

    ``size`` gives a value's size (characters, say). A value larger than ``max_size`` isn't kept.
    """

    def __init__(self, *, max_entries: int, max_size: int, size: Callable[[_V], int]) -> None:
        self.max_entries = max_entries
        self.max_size = max_size
        self.total_size = 0
        self._size = size
        self._items: OrderedDict[Hashable, _V] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Hashable) -> Optional[_V]:
        """The value kept for ``key``, or None."""
        with self._lock:
            value = self._items.get(key)
            if value is not None:
                self._items.move_to_end(key)
        return value

    def put(self, key: Hashable, value: _V) -> None:
        """Keep ``value`` for ``key``, dropping the least recently used values to stay within the bounds."""
        size = self._size(value)
        if size > self.max_size:
            return
        with self._lock:
            if key in self._items:
                return
            self._items[key] = value
            self.total_size += size
            while len(self._items) > self.max_entries or self.total_size > self.max_size:
                self.total_size -= self._size(self._items.popitem(last=False)[1])

    def values(self) -> list[_V]:
        with self._lock:
            return list(self._items.values())

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self.total_size = 0

    def __len__(self) -> int:
        return len(self._items)
