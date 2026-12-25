# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Build-scoped state dependency tracking and package withdrawal."""

import asyncio

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.extension.data.dependencies import StateDependencies
from openjiuwen.core.extension.data.state_models import StateAddress, StateSnapshot


@pytest.mark.asyncio
async def test_drop_package_invalidates_inflight_read():
    dependencies = StateDependencies()
    render_id = dependencies.begin("target")
    address = StateAddress("pkg", "key", "application")
    started, release = asyncio.Event(), asyncio.Event()

    async def load() -> StateSnapshot:
        started.set()
        await release.wait()
        return StateSnapshot(True, {"v": 1}, 1)

    task = asyncio.create_task(dependencies.read(render_id, address, load))
    await started.wait()
    try:
        dependencies.drop_package("pkg")
        release.set()
        with pytest.raises(BaseError, match="state build has ended or was withdrawn"):
            await task
        with pytest.raises(BaseError, match="state build has ended or was withdrawn"):
            dependencies.commit(render_id, "target")
        assert dependencies.target_reads() == {}
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
