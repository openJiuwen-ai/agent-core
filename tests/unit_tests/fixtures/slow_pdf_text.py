# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A PDF text reader that shows whether the event loop stayed free while it ran."""

from __future__ import annotations

import asyncio
import threading


class SlowPdfText:
    """Patch ``read`` in for ``extract_pdf_text`` and run ``release()`` next to the call under test.

    ``read`` waits until ``release`` runs on the event loop, which it can only do while the read
    runs off the loop; ``free`` records, for each read, whether that happened within two seconds.
    """

    def __init__(self, text: str = "The code is K7") -> None:
        self.text = text
        self.free: list[bool] = []
        self._started = threading.Event()
        self._released = threading.Event()

    def read(self, _data: bytes) -> str:
        self._started.set()
        self.free.append(self._released.wait(timeout=2))
        return self.text

    async def release(self) -> None:
        for _ in range(200):
            if self._started.is_set():
                break
            await asyncio.sleep(0.01)
        self._released.set()
