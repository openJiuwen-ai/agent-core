from __future__ import annotations

import asyncio
import io
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from openjiuwen.harness.personal_context import visual_assets as assets
from openjiuwen.harness.personal_context import visual_io


def png():
    stream = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(stream, format="PNG")
    return stream.getvalue()


@pytest.fixture
def visual_threads(monkeypatch):
    threads = []

    def tracked_thread(**kwargs):
        thread = threading.Thread(**kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(visual_io, "threading", SimpleNamespace(**{**vars(threading), "Thread": tracked_thread}))
    yield threads
    for thread in threads:
        thread.join(30)
        assert not thread.is_alive()


async def finish_threads(threads):
    for thread in threads:
        await asyncio.to_thread(thread.join, 30)
        assert not thread.is_alive()


@pytest.mark.asyncio
async def test_visual_io_timeout_keeps_slots_bounded_without_blocking_loop(tmp_path, monkeypatch, visual_threads):
    release = threading.Event()
    entered = [asyncio.Event() for _ in range(4)]
    loop = asyncio.get_running_loop()

    def slow(index, **kwargs):
        loop.call_soon_threadsafe(entered[index].set)
        release.wait()

    async def timeout_after_workers_start(future, *, timeout):
        await asyncio.gather(*(event.wait() for event in entered))
        future.cancel()
        raise TimeoutError("controlled I/O timeout")

    monkeypatch.setattr(visual_io.asyncio, "wait_for", timeout_after_workers_start)

    tasks = [asyncio.create_task(visual_io.run_visual_io(slow, index, home=tmp_path,
              service_id="notes", run_id=f"run-{index}", timeout_seconds=0.05)) for index in range(4)]
    try:
        async with asyncio.timeout(5):
            results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(result, ValueError) for result in results)
        with pytest.raises(ValueError, match="busy"):
            await visual_io.run_visual_io(slow, 0, home=tmp_path, service_id="notes", run_id="extra")
    finally:
        release.set()
        await finish_threads(visual_threads)


@pytest.mark.asyncio
async def test_cancelled_writer_is_cleaned_after_its_disk_step_and_cannot_restart(tmp_path, monkeypatch, visual_threads):
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    root = assets.visual_run_root(tmp_path, "notes", "run-1")
    original = Path.mkdir

    def slow_mkdir(path, *args, **kwargs):
        if path == root:
            loop.call_soon_threadsafe(entered.set)
            release.wait()
        return original(path, *args, **kwargs)

    async def timeout_after_writer_starts(future, *, timeout):
        await entered.wait()
        future.cancel()
        raise TimeoutError("controlled I/O timeout")

    monkeypatch.setattr(Path, "mkdir", slow_mkdir)
    monkeypatch.setattr(visual_io.asyncio, "wait_for", timeout_after_writer_starts)
    task = asyncio.create_task(visual_io.run_visual_io(assets.store_visual_asset, png(), home=tmp_path,
                              service_id="notes", run_id="run-1", image_id="one", timeout_seconds=0.05))
    try:
        async with asyncio.timeout(5):
            with pytest.raises(ValueError, match="timed out"):
                await task
        visual_io.schedule_visual_cleanup(tmp_path, "notes", "run-1")
        assert not root.exists()
    finally:
        release.set()
    await finish_threads(visual_threads)
    with pytest.raises(ValueError, match="closed"):
        await visual_io.run_visual_io(assets.store_visual_asset, png(), home=tmp_path,
                                     service_id="notes", run_id="run-1", image_id="two")
    assert not root.exists()


@pytest.mark.asyncio
async def test_startup_cleanup_preserves_open_chinese_service_run(tmp_path, visual_threads):
    image = await visual_io.run_visual_io(assets.store_visual_asset, png(), home=tmp_path,
                                        service_id="中文来源", run_id="run-1", image_id="one")
    assets.cleanup_stale_visual_inputs(tmp_path)
    assert Path(image["path"]).exists()
    visual_io.schedule_visual_cleanup(tmp_path, "中文来源", "run-1")
    await finish_threads(visual_threads)
    assert not Path(image["path"]).exists()


def test_text_cleanup_does_not_register_empty_runs(tmp_path):
    for index in range(1000):
        visual_io.schedule_visual_cleanup(tmp_path, "text", f"run-{index}")
    assert not any(key[0] == str(tmp_path) for key in visual_io._RUNS)
