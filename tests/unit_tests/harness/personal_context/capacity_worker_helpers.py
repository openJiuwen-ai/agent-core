# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Capacity test helpers for deterministic commits and disposable workers."""

import asyncio
import json
import subprocess
from pathlib import Path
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


def inject_worker(monkeypatch, tmp_path, body):
    script = tmp_path / "injected_capacity_worker.py"
    module = Path(capacity.__file__).with_name("_capacity_worker.py")
    script.write_text(
        "import sys, time, os, runpy, json, threading\nfrom pathlib import Path\n"
        "sys.path[:] = json.loads(sys.argv[2])\n"
        "protocol = sys.stdout\nsys.stdout = sys.stderr\n"
        f"sys.path.insert(0, {str(module.parents[3])!r})\n"
        "from openjiuwen.harness.personal_context import context_capacity as capacity\n"
        f"serve = runpy.run_path({str(module)!r})['serve']\n"
        + body + "\n"
        "sys.stdout = protocol\nserve(float(sys.argv[1]))\n",
        encoding="utf-8",
    )
    real_launch = subprocess.Popen

    def launch(args, **kwargs):
        # Replace only the script argument, not process creation or protocol IO.
        return real_launch([*args[:3], str(script), *args[4:]], **kwargs)

    monkeypatch.setattr(capacity.subprocess, "Popen", launch)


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
