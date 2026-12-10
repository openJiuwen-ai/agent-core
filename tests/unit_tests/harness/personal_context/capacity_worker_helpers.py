# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Capacity test helpers for deterministic commits and disposable workers."""

import asyncio
import json
from unittest.mock import patch

from openjiuwen.harness.personal_context import _capacity_commit
from openjiuwen.harness.personal_context import context_capacity as capacity


def commit_without_deadline(manifest, *, deadline, cancelled):
    assert not cancelled()
    return _capacity_commit.commit(
        json.loads(manifest.read_text(encoding="utf-8")), seconds=float("inf"), deadline=deadline,
    )


def maintain_without_deadline(home, *, limit_bytes, commit_candidate=commit_without_deadline):
    """Run the real capacity policy without process or disk timing as a test input."""
    return capacity.maintain_capacity(
        home, limit_bytes=limit_bytes, deadline=float("inf"), commit_candidate=commit_candidate,
    )


async def until(predicate, timeout=30):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


async def ready_worker(home):
    with patch.object(capacity, "_WORKER_STARTUP_SECONDS", float("inf")):
        worker = capacity._warm_capacity_worker(home)
        assert worker is not None
        try:
            ready = await asyncio.wait_for(asyncio.shield(worker["ready"]), 30)
            assert ready == {"ready": True}, ready
        except (Exception, asyncio.CancelledError):
            await capacity._close_capacity_worker(home)
            raise
    return worker
