# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import pytest

from openjiuwen.core.session.stream.emitter import AsyncStreamQueue


def test_async_stream_queue_rejects_bool_maxsize():
    with pytest.raises(TypeError, match="maxsize must be an integer"):
        AsyncStreamQueue(maxsize=True)
    with pytest.raises(TypeError, match="maxsize must be an integer"):
        AsyncStreamQueue(maxsize=False)

    q0 = AsyncStreamQueue(maxsize=0)
    q2 = AsyncStreamQueue(maxsize=2)
    assert q0.is_closed is False
    assert q2.is_closed is False
